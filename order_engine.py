#!/usr/bin/env python3
"""
⚡ JARVIS MULTI-BROKER MTF & EQUITY ORDER ENGINE
================================================
Supports dynamic order placement across multiple Indian brokers via Telegram:
1. Brokers Supported:
   - Upstox API v2 : MTF (Margin Trading Facility), Delivery (D), Intraday (I)
   - DhanHQ API v2 : MTF (Margin Trading Facility / Pay Later), Delivery (CNC), Intraday (INTRADAY)
   - Zerodha Kite  : Delivery (CNC), Intraday (MIS)

2. Sizing Modes:
   - Aggressive   : ₹1,50,000 (1.5L exposure)
   - Moderate     : ₹1,00,000 (1.0L exposure - Default)
   - Conservative : ₹50,000   (50K / 50% Risk exposure)
   - Custom Size  : e.g. 75k, 200000

3. Stop-Loss Calculation:
   - LOD (Low of Day): Uses intraday Low with slight structural buffer.
   - Regime-Guided   : Adjusts capital & SL based on market_regime.json.
"""

import os
import sys
import csv
import json
import math
import time
import threading
import tempfile
import urllib.request
import urllib.error
import urllib.parse
from pathlib import Path
from datetime import datetime, date, timezone, timedelta

NSE_HOLIDAYS = {
    # 2026 Official Exchange Holidays
    "2026-01-26", "2026-03-03", "2026-03-20", "2026-03-27", "2026-04-03",
    "2026-04-14", "2026-05-01", "2026-05-27", "2026-08-15", "2026-09-04",
    "2026-10-02", "2026-10-20", "2026-11-08", "2026-11-10", "2026-11-24", "2026-12-25",
    # 2027 Projected Exchange Holidays (Statutory / National Holidays)
    "2027-01-26", "2027-03-24", "2027-03-26", "2027-04-14", "2027-05-01",
    "2027-08-15", "2027-10-02", "2027-12-25"
}
NSE_HOLIDAYS_2026 = NSE_HOLIDAYS


def count_trading_days(date_start, date_end):
    """Counts actual trading days (Monday to Friday, excluding exchange holidays) between two dates inclusive."""
    if date_start > date_end:
        return 1
    cur = date_start
    days = 0
    while cur <= date_end:
        if cur.weekday() < 5 and cur.strftime("%Y-%m-%d") not in NSE_HOLIDAYS:
            days += 1
        cur += timedelta(days=1)
    return max(1, days)

# Ensure UTF-8 output on Windows consoles
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_FILE = SCRIPT_DIR / "config_credentials.json"
ORDERS_LOG_FILE = SCRIPT_DIR / "orders_log.json"
REGIME_FILE = SCRIPT_DIR / "market_regime.json"
POSITIONAL_REGIME_FILE = SCRIPT_DIR / "daily_positional_regime.json"
DHAN_CACHE_FILE = SCRIPT_DIR / "dhan_nse_cache.json"
DATA_FILE = SCRIPT_DIR / "data.json"
TRADE_LOG_CSV = SCRIPT_DIR / "trade_log.csv"
TRADE_LOG_JSON = SCRIPT_DIR / "trade_log.json"
SERVER_IP = "80.225.210.222"

IST = timezone(timedelta(hours=5, minutes=30))


def atomic_write_json(file_path, data):
    """Atomically writes JSON to disk using a temporary file to prevent corruption."""
    try:
        p = Path(file_path)
        dir_name = p.parent
        with tempfile.NamedTemporaryFile("w", dir=dir_name, delete=False, encoding="utf-8") as tf:
            json.dump(data, tf, indent=2, ensure_ascii=False)
            temp_name = tf.name
        os.replace(temp_name, str(p))
        return True
    except Exception as ex:
        try:
            with open(file_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            return True
        except Exception:
            return False


def round_to_clean_int(price):
    """Rounds price strictly to a whole integer (no decimal part) for Sell GTT, Limit, or Trail SL."""
    if price is None:
        return 0
    try:
        p = float(price)
        return int(round(p))
    except Exception:
        return 0


STOP_LIMIT_BUFFER_PCT_DEFAULT = 1.0  # % below the trigger (SELL) / above (BUY) for stop-LIMIT orders


def stop_limit_price(trigger_price, side="SELL"):
    """
    Limit price for exchange-resident stop-LIMIT orders (Zerodha GTT, Dhan Forever/STOP_LOSS, Upstox GTT).
    A stop-limit only protects if price is still at/above the limit when it triggers; with the old 0.2% buffer a
    normal gap or fast drop through the trigger left the order resting unfilled while the stock kept falling.
    A SELL limit fills at the best available price at or above the limit, so a wider buffer costs nothing on an
    orderly trigger and only matters when it is needed. Override with config key `stop_limit_buffer_pct` (0.1-5).
    """
    try:
        pct = float((load_config() or {}).get("stop_limit_buffer_pct", STOP_LIMIT_BUFFER_PCT_DEFAULT))
    except Exception:
        pct = STOP_LIMIT_BUFFER_PCT_DEFAULT
    pct = min(5.0, max(0.1, pct))
    trig = float(trigger_price)
    is_sell = str(side).upper() == "SELL"
    out = round_to_clean_int(trig * (1 - pct / 100.0) if is_sell else trig * (1 + pct / 100.0))
    trig_i = round_to_clean_int(trig)
    if is_sell and out >= trig_i:      # low-priced stock: rounding must never put the limit at/above the trigger
        out = max(1, trig_i - 1)
    elif not is_sell and out <= trig_i:
        out = trig_i + 1
    return out


def round_to_tick(price, tick=1.0):
    """
    Rounds price strictly to a clean integer (no decimal part)
    per user strategy preference for all orders, GTT, Limit, and Trail orders.
    """
    return round_to_clean_int(price)


_EXTRA_HOLIDAYS_CACHE = [0.0, set()]


def _config_extra_holidays():
    """Optional config key `extra_market_holidays` (list of YYYY-MM-DD) for exchange closures not yet in NSE_HOLIDAYS.
    Cached for 60s: is_market_open() is called every few seconds by the surveillance loops."""
    if time.time() - _EXTRA_HOLIDAYS_CACHE[0] < 60:
        return _EXTRA_HOLIDAYS_CACHE[1]
    try:
        val = set(str(x)[:10] for x in (load_config() or {}).get("extra_market_holidays", []) or [])
    except Exception:
        val = set()
    _EXTRA_HOLIDAYS_CACHE[0], _EXTRA_HOLIDAYS_CACHE[1] = time.time(), val
    return val


def is_trading_day(d=None):
    """True on a regular NSE trading day: Mon-Fri and not in NSE_HOLIDAYS (or config `extra_market_holidays`).
    `d` may be a date/datetime (IST); default = today in IST."""
    if d is None:
        d = get_ist_now()
    try:
        if d.weekday() >= 5:
            return False
        ds = d.strftime("%Y-%m-%d")
    except Exception:
        return True
    return ds not in NSE_HOLIDAYS and ds not in _config_extra_holidays()


def is_market_open():
    """Returns True if current time is within normal market hours (09:15 - 15:30 IST) on a trading day
    (Mon-Fri, excluding NSE holidays — the holiday check was missing, so the live worker ran on exchange holidays)."""
    now = get_ist_now()
    if not is_trading_day(now):
        return False
    market_open = now.replace(hour=9, minute=15, second=0, microsecond=0)
    market_close = now.replace(hour=15, minute=30, second=0, microsecond=0)
    return market_open <= now <= market_close

# Standard Sizing Presets
MODE_SIZES = {
    "agg": 150000,
    "aggressive": 150000,
    "1.5l": 150000,
    "150k": 150000,
    "mod": 100000,
    "moderate": 100000,
    "1l": 100000,
    "100k": 100000,
    "low": 50000,
    "conservative": 50000,
    "50k": 50000,
    "risk50": 50000,
    "0.5l": 50000,
}

SUPPORTED_BROKERS = ("upstox", "dhan", "zerodha")

# Common Trader Nicknames & Symbol Aliases (Auto-mapped to official NSE EQ symbols)
COMMON_SYMBOL_ALIASES = {
    "RIL": "RELIANCE",
    "RELIANCEIND": "RELIANCE",
    "SBI": "SBIN",
    "SBIBK": "SBIN",
    "HDFC": "HDFCBANK",
    "HDFCBK": "HDFCBANK",
    "KOTAK": "KOTAKBANK",
    "KOTAKBK": "KOTAKBANK",
    "ICICI": "ICICIBANK",
    "ICICIBK": "ICICIBANK",
    "AXIS": "AXISBANK",
    "AXISBK": "AXISBANK",
    "BHARTI": "BHARTIARTL",
    "AIRTEL": "BHARTIARTL",
    "INFOSYS": "INFY",
    "MM": "M&M",
    "TATAMOTOR": "TATAMOTORS",
    "BAJAJAUTO": "BAJAJ-AUTO",
    "LT": "LT",
    "L&T": "LT",
    "JAYNECOND": "JAYNECOIND",
    "DALTACORP": "DELTACORP",
    "SAMBHAV": "SAMBHV",
    "HBLPOWER": "HBLENGINE",
    "INDEGENE": "INDGN",
    "INDGEN": "INDGN",
    "JIO": "JIOFIN",
}


def resolve_symbol(symbol: str) -> str:
    """Normalizes symbol string and resolves trader nicknames / aliases to official NSE symbol."""
    if not symbol:
        return ""
    s_clean = symbol.strip().upper().replace("NSE:", "").replace(".NS", "")
    return COMMON_SYMBOL_ALIASES.get(s_clean, s_clean)


def get_ist_now():
    """Returns current datetime in IST."""
    return datetime.now(timezone.utc).astimezone(IST).replace(tzinfo=None)


def load_config():
    """Loads configuration credentials."""
    for c_path in [CONFIG_FILE, SCRIPT_DIR / "credentials.json"]:
        if c_path.is_file():
            try:
                with open(c_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
    return {}


def save_config(cfg):
    """Saves updated configuration safely."""
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
        return True
    except Exception as e:
        print(f"Error saving config: {e}")
        return False


def get_default_broker():
    """Gets default broker from config (defaults to upstox)."""
    cfg = load_config()
    b = cfg.get("default_broker", "").strip().lower()
    return b if b in SUPPORTED_BROKERS else "upstox"


def set_default_broker(broker_name):
    """Sets default broker in config."""
    b = broker_name.strip().lower()
    if b not in SUPPORTED_BROKERS:
        return False, f"Unsupported broker: {broker_name}. Choose from: {', '.join(SUPPORTED_BROKERS)}"
    cfg = load_config()
    cfg["default_broker"] = b
    if save_config(cfg):
        return True, b
    return False, "Failed to save configuration"


REGIME_STALE_DAYS = 2  # calendar days; older than this the regime verdict is flagged as stale


def _regime_timestamp(data, path):
    """Best-effort 'as of' datetime (naive IST) for a regime payload: embedded stamp first, file mtime as fallback."""
    for key in ("updated_at", "evaluated_at", "as_of_date"):
        raw = str(data.get(key) or "").replace(" IST", "").strip()
        if raw:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    return datetime.strptime(raw[:19] if fmt.endswith("%S") else raw[:10], fmt)
                except ValueError:
                    continue
    try:
        return datetime.fromtimestamp(path.stat().st_mtime)
    except Exception:
        return None


def load_market_regime():
    """
    Loads the market regime state. When both regime files exist the FRESHER one wins (the old fixed order could
    let an old file shadow a newer one). The result carries regime_age_days / regime_stale / regime_source so
    callers can warn instead of silently trading on a weeks-old verdict.
    """
    best, best_ts, best_path = None, None, None
    for r_path in [REGIME_FILE, POSITIONAL_REGIME_FILE]:
        if not r_path.is_file():
            continue
        try:
            with open(r_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                continue
        except Exception:
            continue
        ts = _regime_timestamp(data, r_path)
        if best is None or (ts is not None and (best_ts is None or ts > best_ts)):
            best, best_ts, best_path = data, ts, r_path
    if best is None:
        return {}
    out = dict(best)
    age = None
    if best_ts is not None:
        try:
            age = round((get_ist_now().replace(tzinfo=None) - best_ts).total_seconds() / 86400.0, 1)
        except Exception:
            age = None
    out["regime_age_days"] = age
    out["regime_stale"] = bool(age is not None and age > REGIME_STALE_DAYS)
    out["regime_source"] = best_path.name
    return out


def parse_size_mode(mode_arg):
    """
    Parses mode argument to exposure or risk target amount in INR.
    Defaults to Institutional Risk-Normalized Sizing (₹1,000 Risk Target).
    Supports 'r500', 'r1k', 'r2k', 'agg', 'mod', '1.5L', '1L', '50k', '75k', or raw numbers.
    """
    if not mode_arg:
        return 1000, "Risk-Normalized (₹1,000 Risk Target - Default)"

    m_clean = str(mode_arg).strip().lower().replace("₹", "").replace(",", "")

    # Risk-Normalized Modes (Fixed INR Risk) - Priority Default
    if m_clean in ("r1k", "risk1k", "1k", "1k_risk", "mod", "default"):
        return 1000, "Risk-Normalized (₹1,000 Risk Target - Default)"
    if m_clean in ("r500", "risk500", "500", "500_risk"):
        return 500, "Risk-Normalized (₹500 Risk Target)"
    if m_clean in ("r2k", "risk2k", "2k", "2k_risk"):
        return 2000, "Risk-Normalized (₹2,000 Risk Target)"

    if m_clean in MODE_SIZES:
        amt = MODE_SIZES[m_clean]
        if amt >= 150000:
            return amt, f"Aggressive (₹{amt/100000:.1f}L)"
        elif amt >= 100000:
            return amt, f"Moderate (₹{amt/100000:.1f}L)"
        else:
            return amt, f"Conservative (₹{amt/1000:.0f}K)"

    if m_clean.endswith("k"):
        try:
            val = float(m_clean[:-1]) * 1000
            return int(val), f"Custom (₹{int(val):,})"
        except ValueError:
            pass
    elif m_clean.endswith("l"):
        try:
            val = float(m_clean[:-1]) * 100000
            return int(val), f"Custom (₹{int(val):,})"
        except ValueError:
            pass

    try:
        val = float(m_clean)
        return int(val), f"Custom (₹{int(val):,})"
    except ValueError:
        return 1000, "Risk-Normalized (₹1,000 Risk Target - Default)"


def resolve_dhan_security_id(symbol, download_if_missing=False):
    """Resolves symbol to Dhan securityId from local cache or Dhan scrip master."""
    sym_u = resolve_symbol(symbol).strip().upper()
    if DHAN_CACHE_FILE.is_file():
        try:
            with open(DHAN_CACHE_FILE, "r", encoding="utf-8") as f:
                c = json.load(f)
                if sym_u in c:
                    return c[sym_u]
        except Exception:
            pass

    # Instant lookup from pre-compiled Master Symbol Registry
    try:
        from master_registry import get_master_symbol
        m_info = get_master_symbol(sym_u)
        if m_info and m_info.get("dhan_id"):
            return m_info["dhan_id"]
    except Exception:
        pass

    if not download_if_missing:
        return None

    # Download Dhan scrip master CSV if not cached and explicitly requested
    try:
        url = "https://images.dhan.co/api-data/api-scrip-master.csv"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            lines = resp.read().decode("utf-8").splitlines()
        reader = csv.DictReader(lines)
        c = {
            row["SEM_TRADING_SYMBOL"]: row["SEM_SMST_SECURITY_ID"]
            for row in reader
            if row.get("SEM_EXM_EXCH_ID") == "NSE" and row.get("SEM_SERIES") == "EQ"
        }
        with open(DHAN_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(c, f)
        return c.get(sym_u)
    except Exception as e:
        print(f"Error resolving Dhan securityId: {e}")
        return None


def fetch_live_quote(symbol):
    """
    Fetches live quote for a symbol from Upstox API v2 with automatic fallback.
    Returns dict with ltp, day_low, day_high, prev_close, instrument_key.
    """
    symbol = resolve_symbol(symbol)
    try:
        from upstox_tablet_scanner import get_instrument_key
        instrument_key = get_instrument_key(symbol)
    except Exception:
        instrument_key = f"NSE_EQ|{symbol.upper()}"

    cfg = load_config()
    token = cfg.get("upstox", {}).get("access_token", "").strip()

    if token:
        encoded_key = urllib.parse.quote(instrument_key)
        # Try the V3 quotes endpoint first, then fall back to V2 (verified to return circuit limits + depth).
        # Either way the response key can be 'NSE_EQ:SYMBOL', so we take the first value rather than index by key.
        for _qurl in (
            f"https://api.upstox.com/v3/market-quote/quotes?instrument_key={encoded_key}",
            f"https://api.upstox.com/v2/market-quote/quotes?instrument_key={encoded_key}",
        ):
            req = urllib.request.Request(_qurl, headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": "Jarvis-Order-Engine"
            })

            try:
                with urllib.request.urlopen(req, timeout=8) as resp:
                    data = json.loads(resp.read().decode())
                    quote_map = data.get("data", {})
                    first_q = next(iter(quote_map.values()), {}) if quote_map else {}

                    ltp = first_q.get("last_price")
                    ohlc = first_q.get("ohlc", {})
                    day_low = ohlc.get("low")
                    day_high = ohlc.get("high")
                    day_open = ohlc.get("open")
                    prev_close = ohlc.get("close") or first_q.get("prev_close")

                    if ltp and ltp > 0:
                        return {
                            "symbol": symbol.upper(),
                            "instrument_key": instrument_key,
                            "ltp": float(ltp),
                            "day_low": float(day_low) if day_low else float(ltp * 0.985),
                            "day_high": float(day_high) if day_high else float(ltp),
                            "day_open": float(day_open) if day_open else float(ltp),
                            "prev_close": float(prev_close) if prev_close else float(ltp),
                            "upper_circuit_limit": float(first_q.get("upper_circuit_limit") or 0.0),
                            "lower_circuit_limit": float(first_q.get("lower_circuit_limit") or 0.0),
                            "total_buy_quantity": int(first_q.get("total_buy_quantity") or 0),
                            "total_sell_quantity": int(first_q.get("total_sell_quantity") or 0),
                            "depth": first_q.get("depth", {}),
                            "timestamp": first_q.get("timestamp"),
                            # False when the broker omitted OHLC and day_low/high/open above are synthetic stand-ins
                            "ohlc_real": bool(day_low and day_high and day_open),
                            "source": "Upstox Live Quote"
                        }, None
            except Exception:
                continue

    # Fallback 1: data.json scanner cache
    sc_data = get_symbol_scanner_data(symbol)
    if sc_data and sc_data.get("ltp"):
        return {
            "symbol": symbol.upper(),
            "instrument_key": instrument_key,
            "ltp": float(sc_data["ltp"]),
            "day_low": float(sc_data.get("day_low") or sc_data["ltp"] * 0.985),
            "day_high": float(sc_data.get("day_high") or sc_data["ltp"]),
            "day_open": float(sc_data.get("day_open") or sc_data["ltp"]),
            "prev_close": float(sc_data.get("prev_close") or sc_data["ltp"]),
            "source": "Scanner Cache (data.json)"
        }, None

    # Fallback 2: Yahoo Finance API (supports both NSE .NS and BSE .BO tickers like NSE.BO)
    clean_s = symbol.upper().replace(".NS", "").replace("NSE:", "").replace(".BO", "").replace("BSE:", "")
    for suffix in [".NS", ".BO"]:
        try:
            yf_url = f"https://query1.finance.yahoo.com/v8/finance/chart/{clean_s}{suffix}?interval=1d&range=1d"
            req_yf = urllib.request.Request(yf_url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
            with urllib.request.urlopen(req_yf, timeout=8) as resp:
                data = json.loads(resp.read().decode())
                meta = data["chart"]["result"][0]["meta"]
                ltp = meta.get("regularMarketPrice")
                prev_close = meta.get("chartPreviousClose") or meta.get("previousClose")
                day_high = meta.get("regularMarketDayHigh") or ltp
                day_low = meta.get("regularMarketDayLow") or (ltp * 0.985 if ltp else 0)

                if ltp and ltp > 0:
                    return {
                        "symbol": symbol.upper(),
                        "instrument_key": instrument_key,
                        "ltp": float(ltp),
                        "day_low": float(day_low) if day_low else float(ltp * 0.985),
                        "day_high": float(day_high) if day_high else float(ltp),
                        "day_open": float(ltp),
                        "prev_close": float(prev_close) if prev_close else float(ltp),
                        "source": f"Yahoo Finance ({clean_s}{suffix})"
                    }, None
        except Exception:
            continue
    return None, f"Quote fetch failed across all sources for {symbol}"

    return None, f"Could not retrieve quote for {symbol}"


_ON_DEMAND_SCANNER_CACHE = {}  # {symbol: (timestamp, data_dict)}
_ON_DEMAND_CACHE_TTL = 45  # 45 seconds cache to keep interactive preview switches instant


def get_symbol_scanner_data(symbol):
    """
    Retrieves 3m ORB, SS, PDH, and RVOL metrics from data.json if available.
    If the stock is not in data.json (non-watchlist stock e.g. /buy RIL agg),
    dynamically calculates live 3m ORB, PDH, 10 EMA stretch, RVOL, and NR
    using Upstox API v2 (or fallback) so the user gets the identical rich banner.
    """
    if not symbol:
        return None

    sym_u = resolve_symbol(symbol).strip().upper()

    # 1. Fast cache check from data.json (watchlist stocks)
    if DATA_FILE.is_file():
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            for s in d.get("stocks", []):
                s_sym = resolve_symbol(s.get("symbol", "")).strip().upper()
                if s_sym == sym_u:
                    return s
        except Exception:
            pass

    # 2. In-memory TTL cache for recently fetched non-watchlist stocks (45s TTL)
    now_ts = time.time()
    cached = _ON_DEMAND_SCANNER_CACHE.get(sym_u)
    if cached and (now_ts - cached[0]) < _ON_DEMAND_CACHE_TTL:
        return cached[1]

    # 3. Dynamic on-demand calculation for non-watchlist stocks (e.g. /buy RIL agg)
    try:
        from upstox_tablet_scanner import (
            load_upstox_token,
            fetch_upstox_symbol_data,
            fetch_fallback_data,
            compute_metrics
        )
        token = load_upstox_token()
        raw_stk = None
        if token:
            try:
                raw_stk = fetch_upstox_symbol_data(sym_u, token)
            except Exception:
                pass

        if not raw_stk or not raw_stk.get("ltp"):
            raw_stk = fetch_fallback_data(sym_u)

        if raw_stk and raw_stk.get("ltp"):
            metrics = compute_metrics(raw_stk)
            full_data = dict(raw_stk)
            full_data.update(metrics)

            c_highs = [c["h"] for c in raw_stk.get("candles", []) if isinstance(c, dict) and "h" in c]
            if not full_data.get("day_high"):
                full_data["day_high"] = max(c_highs) if c_highs else (raw_stk.get("ltp") or 0.0)

            # Map fields explicitly expected by evaluate_strategy_checklist
            if metrics.get("is_reversal"):
                full_data["orb_status"] = "L➔H"
            else:
                full_data["orb_status"] = metrics.get("orb_status")

            full_data["is_ss"] = bool(raw_stk.get("is_strong_start", False))
            full_data["is_narrow_prev_day"] = bool(raw_stk.get("is_narrow_prev_day", False))
            full_data["prev_range_ratio"] = raw_stk.get("prev_range_ratio")
            full_data["is_inside_day"] = bool(raw_stk.get("is_inside_day", False))
            full_data["rvol"] = round(raw_stk["rvol"], 2) if raw_stk.get("rvol") is not None else None
            full_data["symbol"] = sym_u

            _ON_DEMAND_SCANNER_CACHE[sym_u] = (now_ts, full_data)
            return full_data
    except Exception as e:
        print(f"Dynamic scanner telemetry calculation note for {symbol}: {e}")

    return None


def get_active_holding_info(symbol):
    """Checks if symbol is in active tracked holdings / open positions for Pyramiding."""
    sym = symbol.strip().upper()
    th_file = SCRIPT_DIR / "tracked_holdings.json"
    if th_file.is_file():
        try:
            with open(th_file, "r", encoding="utf-8") as f:
                th = json.load(f)
                if sym in th:
                    return th[sym]
        except Exception:
            pass
    return None


# ---------------------------------------------------------
# Sector & Industry Theme Clustering Engine
# ---------------------------------------------------------
SECTOR_THEME_RULES = [
    ('Pharma & Healthcare', '💊', ['pharma', 'health', 'medic', 'biotech', 'hospital', 'drug', 'diagnost', 'vijaya', 'fdc', 'cohance', 'hcare']),
    ('Banking & Financials', '🏦', ['bank', 'financ', 'nbfc', 'brok', 'invest', 'insur', 'amc', 'wealth', 'fin', 'sgfin']),
    ('Auto & Ancillaries', '🚗', ['auto', 'motor', 'tyre', 'wheel', 'ancilar', 'vehicle', 'ev ']),
    ('Electronics & EMS', '🔌', ['ems', 'electronic', 'semiconduct', 'pcb', 'cyientdlm', 'centum']),
    ('Defence & Aerospace', '🛡️', ['defen', 'aerospace', 'ship build', 'missile', 'naval', 'rostech', 'unimech', 'marine']),
    ('Capital Goods & Industrial', '⚙️', ['capital goods', 'industrial', 'power equip', 'machin', 'electr', 'engineer']),
    ('IT & Software', '💻', ['software', 'information tech', 'it enabled', 'tech', 'data', 'cloud', 'digital', 'saas']),
    ('Metals & Mining', '⛏️', ['metal', 'mining', 'steel', 'iron', 'alumin', 'zinc', 'copper']),
    ('Realty & Infra', '🏗️', ['realty', 'real estate', 'construct', 'infra', 'cement', 'pipe', 'housing']),
    ('FMCG & Consumption', '🛒', ['fmcg', 'consumer', 'food', 'beverag', 'jewel', 'retail', 'hotel', 'dairy', 'sugar', 'restaur', 'brew', 'distill', 'personal care', 'westlife', 'cupid', 'e- commerce', 'timex']),
    ('Chemicals & Fertilisers', '🧪', ['chemic', 'fertili', 'agric', 'pest']),
    ('Energy & Power', '⚡', ['power', 'oil', 'gas', 'energy', 'solar', 'renew', 'refin']),
    ('Textiles & Apparel', '🧵', ['textil', 'apparel', 'garment', 'fashion', 'cotton', 'yarn', 'fabric']),
    ('Logistics & Shipping', '🚢', ['logistic', 'freight', 'transport', 'shipping', 'port', 'courier', 'shadowfax']),
    ('Media & Telecom', '📡', ['media', 'telecom', 'entertain', 'broadcasting', 'publish', 'network', 'cable']),
    ('Services & Commercial', '💼', ['services', 'commercial', 'staffing', 'quess', 'innovision', 'urbanco', 'enginersin'])
]

_SECTOR_LOOKUP_CACHE = {}

def resolve_sector_theme(symbol, industry=None, quote_data=None):
    """
    Resolves symbol to institutional Sector/Theme and emoji icon.
    Checks memory cache, candidate files, Nifty 500 constituents, and keyword rules.
    """
    sym = (symbol or "").strip().upper()
    if not sym:
        return {"theme": "General Equities", "icon": "🏢"}
    if sym in _SECTOR_LOOKUP_CACHE and not industry:
        return _SECTOR_LOOKUP_CACHE[sym]

    ind_str = str(industry or "").strip().lower()
    tag_str = ""
    name_str = ""

    # Check quote_data or candidate lists if industry not passed
    if not ind_str:
        q = quote_data or {}
        ind_str = str(q.get("industry") or "").strip().lower()
        tag_str = str(q.get("sector_tag") or "").strip().lower()
        name_str = str(q.get("name") or "").strip().lower()

    if not ind_str:
        for fpath in [SCRIPT_DIR / "candidates_merged.json", SCRIPT_DIR / "data.json"]:
            if fpath.is_file():
                try:
                    with open(fpath, "r", encoding="utf-8") as f:
                        cd = json.load(f)
                    c_list = cd.get("candidates", []) or cd.get("merged_candidates", [])
                    for item in c_list:
                        if item.get("symbol", "").upper() == sym:
                            ind_str = str(item.get("industry") or "").strip().lower()
                            tag_str = str(item.get("sector_tag") or "").strip().lower()
                            name_str = str(item.get("name") or "").strip().lower()
                            break
                except Exception:
                    pass
            if ind_str:
                break

    if not ind_str:
        n500_f = SCRIPT_DIR / "nifty500_constituents.json"
        if n500_f.is_file():
            try:
                with open(n500_f, "r", encoding="utf-8") as f:
                    n500 = json.load(f)
                for item in n500:
                    if item.get("symbol", "").upper() == sym:
                        ind_str = str(item.get("industry") or "").strip().lower()
                        name_str = str(item.get("name") or "").strip().lower()
                        break
            except Exception:
                pass

    combined = f"{sym.lower()} {ind_str} {tag_str} {name_str}"
    resolved_theme = "General Equities"
    resolved_icon = "🏢"

    for theme, icon, kw_list in SECTOR_THEME_RULES:
        if any(kw in combined for kw in kw_list):
            resolved_theme = theme
            resolved_icon = icon
            break

    res = {"theme": resolved_theme, "icon": resolved_icon}
    _SECTOR_LOOKUP_CACHE[sym] = res
    return res


def _measured_bo_failure_text(regime):
    """Message text for breakout failure in a weak regime: the MEASURED rate from the regime file
    (breakout_quality.bo_failure_pct) instead of a hardcoded '80%+'. Display only."""
    try:
        bq = (regime or {}).get("breakout_quality") or {}
        pct = bq.get("bo_failure_pct")
        if pct is not None:
            sf = bq.get("bo_sf_ratio")
            return f"Measured breakout failure {float(pct):.0f}%" + (f" (S/F {float(sf):.2f})." if sf is not None else ".")
    except Exception:
        pass
    return "High breakout failure risk in this regime (no measured rate available)."


def evaluate_strategy_checklist(symbol, quote_data=None, calc_data=None):
    """
    Evaluates 8 core strategy rules:
    1. Regime Health (Macro & Bonde Breadth)
    2. Dynamic ORB High Breakout (LTP > ORB High)
    3. Previous Day High (PDH) Cleared
    4. Strong Start (SS) Signature
    5. Relative Volume (RVOL) Participation
    6. Stop-Loss / LOD Risk Proximity (<= 4.0% risk)
    7. 10 EMA Extension / Stretch (< 3.5%)
    8. Previous Day Narrow Range (NR) & Contraction
    """
    sc_data = get_symbol_scanner_data(symbol)
    regime = load_market_regime()
    state_code = str(regime.get("state_code") or regime.get("regime_code") or "NORMAL").upper()
    state_label = regime.get("state_label") or regime.get("regime_badge") or state_code
    alloc_pct = regime.get("swing_allocation_pct", 100)

    ltp = (calc_data or {}).get("ltp") or (quote_data or {}).get("ltp") or (sc_data or {}).get("ltp", 0)
    day_low = (calc_data or {}).get("day_low") or (quote_data or {}).get("day_low") or (sc_data or {}).get("day_low", 0)
    risk_pct = (calc_data or {}).get("risk_pct")
    if risk_pct is None and ltp and day_low:
        risk_pct = round(((ltp - day_low) / ltp) * 100, 2)

    checklist = []
    warnings = []
    gap_ext_pct = None
    upper_wick_pct = None

    # 1. Regime Permission (EXPANSION, NORMAL, NEUTRAL permitted; DEFENSIVE & WASHOUT blocked)
    is_defensive = state_code in ("DEFENSIVE", "DEFENSIVE_WATERFALL", "CLIMAX", "WASHOUT") or alloc_pct == 0
    if regime.get("regime_stale"):
        warnings.append(f"STALE REGIME: {regime.get('regime_source')} is {regime.get('regime_age_days')} days old — verdict may be outdated; check the regime job.")
    if is_defensive:
        checklist.append({
            "rule": "Market Regime",
            "passed": False,
            "badge": "⚠️",
            "text": f"⚠️ <b>Regime:</b> {state_code} (Caution: Defensive Breadth)" + (" ⏰ STALE DATA" if regime.get("regime_stale") else ""),
            "detail": _measured_bo_failure_text(regime) + " Capital preservation active."
        })
        warnings.append(f"Regime Warning: Market state is {state_code} (0% swing allocation). High breakout failure risk.")
    else:
        checklist.append({
            "rule": "Market Regime",
            "passed": True,
            "badge": "✅",
            "text": f"✅ <b>Regime:</b> {state_code} (Supportive)",
            "detail": "Market breadth is supportive of long setups."
        })

    # 2. Dynamic ORB Breakout
    orb_status = sc_data.get("orb_status") if sc_data else None
    orb_high = sc_data.get("orb_high") if sc_data else None
    if sc_data and orb_status:
        # First-Swing ORB: breakout = completed 3m bar CLOSED above the locked First High (status computed by scanner).
        if orb_status in ("H", "L➔H"):
            lbl = "Above ORB High" if orb_status == "H" else "Reversal L➔H Breakout"
            checklist.append({
                "rule": "ORB Breakout",
                "passed": True,
                "badge": "✅",
                "text": f"✅ <b>ORB:</b> {lbl} (₹{orb_high:.1f})" if orb_high else f"✅ <b>ORB:</b> {lbl}",
                "detail": "Trading above Opening Range High"
            })
        else:
            checklist.append({
                "rule": "ORB Breakout",
                "passed": False,
                "badge": "⚠️",
                "text": f"⚠️ <b>ORB:</b> Below ORB-H (₹{orb_high:.1f})" if orb_high else f"⚠️ <b>ORB:</b> In Range ({orb_status})",
                "detail": "Price has not broken above Opening Range High"
            })
            warnings.append(f"ORB Setup: Stock has not broken above Opening Range High (ORB: {orb_status}).")
    else:
        day_high = (quote_data or {}).get("day_high", ltp)
        if ltp and day_high and ltp >= day_high * 0.992:
            checklist.append({
                "rule": "Day High",
                "passed": True,
                "badge": "✅",
                "text": f"✅ <b>Day High:</b> Trading near High of Day (₹{day_high:.1f})",
                "detail": "Trading near daily high"
            })
        else:
            checklist.append({
                "rule": "Day High",
                "passed": False,
                "badge": "⚠️",
                "text": f"⚠️ <b>Day High:</b> Below Day High (₹{day_high:.1f})",
                "detail": "Not trading near daily high"
            })
            warnings.append(f"Day High: Not trading near high of day (Day High: ₹{day_high:.1f}).")

    # 3. Previous Day High (PDH) Cleared
    pdh = sc_data.get("pdh") if sc_data else None
    pdh_broken = sc_data.get("pdh_broken") if sc_data else False
    if sc_data and pdh:
        if pdh_broken or (ltp and ltp > pdh):
            checklist.append({
                "rule": "PDH Cleared",
                "passed": True,
                "badge": "✅",
                "text": f"✅ <b>PDH:</b> Cleared Prev Day High (₹{pdh:.1f})",
                "detail": "Overhead daily resistance taken out"
            })
        else:
            dist = round(((pdh - ltp) / ltp) * 100, 1) if ltp else 0
            checklist.append({
                "rule": "PDH Cleared",
                "passed": False,
                "badge": "⚠️",
                "text": f"⚠️ <b>PDH:</b> Below Prev Day High (₹{pdh:.1f} | -{dist}%)",
                "detail": "Overhead daily resistance ahead"
            })
            warnings.append(f"PDH Resistance: Below Previous Day High (₹{pdh:.1f}, -{dist}% away).")
    elif quote_data and quote_data.get("prev_close"):
        pc = quote_data["prev_close"]
        if ltp > pc:
            cg = round(((ltp - pc) / pc) * 100, 1)
            checklist.append({
                "rule": "Day Trend",
                "passed": True,
                "badge": "✅",
                "text": f"✅ <b>Day Trend:</b> Above Prev Close (+{cg}%)",
                "detail": "Positive daily momentum"
            })
        else:
            cg = round(((ltp - pc) / pc) * 100, 1)
            checklist.append({
                "rule": "Day Trend",
                "passed": False,
                "badge": "⚠️",
                "text": f"⚠️ <b>Day Trend:</b> Below Prev Close ({cg}%)",
                "detail": "Negative daily momentum"
            })
            warnings.append(f"Day Trend: Stock is trading below yesterday's close ({cg}%).")

    # 4. Strong Start (SS) Signature
    is_ss = sc_data.get("is_ss") if sc_data else None
    if is_ss is None and quote_data:
        o = quote_data.get("day_open", ltp)
        l = quote_data.get("day_low", ltp)
        pc = quote_data.get("prev_close", ltp)
        is_ss = (o > pc) and (l >= pc * 0.995)
    if is_ss:
        checklist.append({
            "rule": "Strong Start",
            "passed": True,
            "badge": "✅",
            "text": "✅ <b>Strong Start:</b> Confirmed (Held above Prev Close)",
            "detail": "Pine Script SS criteria satisfied"
        })
    else:
        checklist.append({
            "rule": "Strong Start",
            "passed": False,
            "badge": "⚠️",
            "text": "⚠️ <b>Strong Start:</b> Not Qualified",
            "detail": "Opened below PC or breached low buffer"
        })
        warnings.append("Strong Start: Did not qualify as Strong Start today (opened weak or broke low buffer).")

    # 5. Relative Volume (RVOL) Participation
    rvol = sc_data.get("rvol") if sc_data else None
    if rvol is not None:
        if rvol >= 1.0:
            checklist.append({
                "rule": "Volume Surge",
                "passed": True,
                "badge": "✅",
                "text": f"✅ <b>Volume:</b> RVOL {rvol:.2f}x (Institutional Surge)",
                "detail": "Volume exceeding 20-day baseline"
            })
        else:
            # Aligned with the Volume Participation hard gate (>= 1.0x). The old 0.75-1.0x "Moderate ✅" band showed a
            # green tick on stocks that fail the hard gate.
            checklist.append({
                "rule": "Volume Surge",
                "passed": False,
                "badge": "⚠️",
                "text": f"⚠️ <b>Volume:</b> RVOL {rvol:.2f}x (Low Participation)",
                "detail": "Volume below the 1.0x time-of-day hard gate"
            })
            warnings.append(f"Volume: Low relative volume (RVOL {rvol:.2f}x under 1.0x baseline).")

    # 6. Stop-Loss / LOD Risk Proximity
    if risk_pct is not None:
        if risk_pct <= 3.0:
            checklist.append({
                "rule": "Stop Distance",
                "passed": True,
                "badge": "✅",
                "text": f"✅ <b>Stop Distance:</b> {risk_pct:.1f}% (Tight Risk under 3%)",
                "detail": "Clean structural risk to Day Low"
            })
        elif risk_pct <= 4.0:
            checklist.append({
                "rule": "Stop Distance",
                "passed": True,
                "badge": "✅",
                "text": f"✅ <b>Stop Distance:</b> {risk_pct:.1f}% (Acceptable within 4%)",
                "detail": "Reasonable distance to Day Low"
            })
        else:
            checklist.append({
                "rule": "Stop Distance",
                "passed": False,
                "badge": "⚠️",
                "text": f"⚠️ <b>Stop Distance:</b> {risk_pct:.1f}% (WIDE over 4.0% limit)",
                "detail": "Excessive distance to LOD stop-loss"
            })
            warnings.append(f"Wide Stop-Loss: Distance to Day Low is {risk_pct:.1f}% (over 4.0% optimal threshold). High drawdown risk.")

    # 7. 10 EMA Stretch / Overextension (Strict Institutional Calibration: Prime <= 0.6%, Normal <= 1.5%, Extended > 3.0%)
    stretch_pct = sc_data.get("stretch_pct") if sc_data else None
    if stretch_pct is not None:
        sign = "+" if stretch_pct >= 0 else ""
        if stretch_pct <= 0.6:
            checklist.append({
                "rule": "10 EMA Stretch",
                "passed": True,
                "badge": "🟢",
                "text": f"🟢 <b>10 EMA Stretch:</b> {sign}{stretch_pct:.1f}% (Prime Coil)",
                "detail": "Tight base coiling near 10 EMA - Micro-risk entry"
            })
        elif stretch_pct <= 1.5:
            checklist.append({
                "rule": "10 EMA Stretch",
                "passed": True,
                "badge": "⚪",
                "text": f"⚪ <b>10 EMA Stretch:</b> {sign}{stretch_pct:.1f}% (Healthy Momentum)",
                "detail": "Healthy 3m momentum expansion near 10 EMA"
            })
        elif stretch_pct <= 3.0:
            checklist.append({
                "rule": "10 EMA Stretch",
                "passed": True,
                "badge": "⚪",
                "text": f"⚪ <b>10 EMA Stretch:</b> {sign}{stretch_pct:.1f}% (Controlled Extension)",
                "detail": "Extended but within strict 3.0% risk threshold"
            })
        else:
            checklist.append({
                "rule": "10 EMA Stretch",
                "passed": False,
                "badge": "⚠️",
                "text": f"⚠️ <b>10 EMA Stretch:</b> {sign}{stretch_pct:.1f}% (Extended > 3.0%)",
                "detail": "Price overextended from 10 EMA - High trap / chase risk"
            })
            warnings.append(f"Overextended: Price is stretched {sign}{stretch_pct:.1f}% above 10 EMA (>3.0% limit). High trap / pullback risk.")

    # 7b. 50 SMA Daily Climax Advisory Check (Prior-Close Inputs)
    atr14 = float((sc_data.get("atr14") if sc_data else 0) or (quote_data or {}).get("atr14") or (calc_data or {}).get("atr14") or 0)
    sma50 = float((sc_data.get("sma50") if sc_data else 0) or (quote_data or {}).get("sma50") or (calc_data or {}).get("sma50") or 0)
    prev_close_val = float((quote_data or {}).get("prev_close") or (calc_data or {}).get("prev_close") or 0)
    atr_mult = None
    if prev_close_val > 0 and sma50 > 0 and atr14 > 0:
        atr_mult = round((prev_close_val - sma50) / atr14, 2)
    elif sc_data and sc_data.get("atr_mult") is not None:
        atr_mult = sc_data.get("atr_mult")

    is_climax_warning = bool(atr_mult is not None and atr_mult >= 5.0)
    if is_climax_warning:
        checklist.append({
            "rule": "50 SMA Climax",
            "passed": True,
            "badge": "⚠️",
            "text": f"⚠️ <b>50 SMA Climax:</b> +{atr_mult:.1f}x ATR (High Extension - Advisory)",
            "detail": "Stock is extended > 5x ATR above 50 SMA. Maintain trailing stop discipline."
        })
        warnings.append(f"Climax Warning: Stock is +{atr_mult:.1f}x ATR above daily 50 SMA. Caution against chasing extended runs.")

    # 8. Previous Day Narrow Range (NR) & Volatility Contraction
    prev_range_ratio = sc_data.get("prev_range_ratio") if sc_data else None
    is_inside_day = bool(sc_data.get("is_inside_day")) if sc_data else False
    is_narrow_prev = bool(sc_data.get("is_narrow_prev_day")) if sc_data else False
    if prev_range_ratio is not None or is_inside_day or is_narrow_prev:
        in_tag = " • Inside Day 📦" if is_inside_day else ""
        if (prev_range_ratio is not None and prev_range_ratio <= 0.75) or is_inside_day or is_narrow_prev:
            r_str = f"{prev_range_ratio:.2f}x ATR" if prev_range_ratio is not None else "Coiled"
            checklist.append({
                "rule": "Narrow Range (NR)",
                "passed": True,
                "badge": "💎",
                "text": f"💎 <b>Prev Day NR:</b> Coiled ({r_str}{in_tag})",
                "detail": "Previous session volatility contraction (NR / Inside Day) setup"
            })
        else:
            checklist.append({
                "rule": "Narrow Range (NR)",
                "passed": True,
                "badge": "⚪",
                "text": f"⚪ <b>Prev Day NR:</b> Normal Range ({prev_range_ratio:.2f}x ATR)",
                "detail": "Normal previous day range"
            })

    # 9. Opening Gap Extension Check (Qullamaggie 2.5% Rule)
    open_p = float((quote_data or {}).get("open") or (quote_data or {}).get("day_open") or (quote_data or {}).get("open_price") or 0)
    prev_close = float((quote_data or {}).get("prev_close") or (quote_data or {}).get("close") or 0)
    pdh = float((quote_data or {}).get("prev_day_high") or (sc_data.get("pdh") if sc_data else 0) or 0)
    ref_trigger = pdh if pdh > 0 else prev_close

    if open_p > 0 and ref_trigger > 0:
        gap_ext_pct = ((open_p - ref_trigger) / ref_trigger) * 100.0
        if gap_ext_pct > 2.5:
            checklist.append({
                "rule": "Gap Extension",
                "passed": False,
                "badge": "⚠️",
                "text": f"⚠️ <b>Gap Extension:</b> +{gap_ext_pct:.1f}% (Extended > 2.5%)",
                "detail": "Large opening gap above breakout trigger - Risk of chase trap. Wait for 3m shelf pullback."
            })
            warnings.append(f"Gapped Extended: Open (+{gap_ext_pct:.1f}%) is > 2.5% above breakout trigger. Wait for 3m pullback shelf.")
        else:
            checklist.append({
                "rule": "Gap Extension",
                "passed": True,
                "badge": "✅",
                "text": f"✅ <b>Gap Extension:</b> +{max(0, gap_ext_pct):.1f}% (Controlled <= 2.5%)",
                "detail": "Healthy opening within 2.5% trigger threshold"
            })

    # 10. Candle Range Quality / Upper Wick Trap Check
    day_high_val = float((quote_data or {}).get("day_high") or (calc_data or {}).get("day_high", 0) or 0)
    day_low_val = float(day_low or 0)
    if day_high_val > day_low_val and ltp > 0:
        total_candle_range = day_high_val - day_low_val
        upper_wick = max(0.0, day_high_val - ltp)
        upper_wick_pct = (upper_wick / total_candle_range) * 100.0 if total_candle_range > 0 else 0.0
        if upper_wick_pct > 40.0:
            checklist.append({
                "rule": "Candle Quality",
                "passed": False,
                "badge": "⚠️",
                "text": f"⚠️ <b>Candle Quality:</b> Upper Wick {upper_wick_pct:.0f}% (Rejection Risk)",
                "detail": "Price rejected from high by > 40% of range. Risk of false breakout / bull trap."
            })
            warnings.append(f"Upper Wick Trap: Rejection wick is {upper_wick_pct:.0f}% of range. Ensure price reclaims high before entry.")
        else:
            checklist.append({
                "rule": "Candle Quality",
                "passed": True,
                "badge": "✅",
                "text": f"✅ <b>Candle Quality:</b> Solid Close (Upper Wick: {upper_wick_pct:.0f}%)",
                "detail": "Price trading near the top of its range (controlled upper shadow <= 40%)"
            })

    # 11. Sector Theme Sponsorship / Group Momentum Check
    theme_info = resolve_sector_theme(symbol, quote_data=quote_data)
    theme_name = theme_info.get("theme", "General Equities")
    theme_icon = theme_info.get("icon", "🏢")

    theme_cnt = 1
    try:
        from upstox_tablet_scanner import get_theme_breakout_count
        theme_cnt = get_theme_breakout_count(theme_name)
    except Exception:
        theme_cnt = 1

    if theme_cnt >= 3:
        checklist.append({
            "rule": "Sector Theme",
            "passed": True,
            "badge": "🔥",
            "text": f"🔥 <b>Sector Theme:</b> {theme_icon} {theme_name} ({theme_cnt}+ Active Breakouts - SPONSORED)",
            "detail": f"High institutional group sponsorship ({theme_cnt} stocks breaking out in sync)"
        })
    elif theme_cnt >= 2:
        checklist.append({
            "rule": "Sector Theme",
            "passed": True,
            "badge": "⚡",
            "text": f"⚡ <b>Sector Theme:</b> {theme_icon} {theme_name} ({theme_cnt} Dual Breakouts)",
            "detail": f"Emerging sector momentum ({theme_cnt} stocks moving together)"
        })
    else:
        checklist.append({
            "rule": "Sector Theme",
            "passed": True,
            "badge": theme_icon,
            "text": f"{theme_icon} <b>Sector Theme:</b> {theme_name} (Single Runner)",
            "detail": f"Individual stock momentum in {theme_name}"
        })

    # -------------------------------------------------------------
    # P0-7: Compile Hard Gates (Must All Pass) vs Soft Scores (0-7)
    # -------------------------------------------------------------
    orb_passed = bool(
        (sc_data and orb_status and orb_status in ("H", "L➔H"))
        or (not (sc_data and orb_status) and ltp and day_high and ltp >= day_high * 0.992)
    )
    rvol_val = rvol if rvol is not None else None

    # Fail-closed: missing stretch / RVOL / gap data counts as NOT passed (previously N/A silently passed)
    stretch_passed = bool(stretch_pct is not None and stretch_pct <= 3.0)

    # Stop Distance Collar: Must be <= 4.0% (to prevent wide tail risk) and >= max(1.0%, 0.5x ATR) to clear market noise
    atr_val = quote_data.get("atr14") or quote_data.get("atr_3m") or (sc_data.get("atr14") if sc_data else 0)
    atr_f = float(atr_val) if (atr_val and float(atr_val) > 0) else (ltp * 0.02 if ltp else 1.0)
    min_stop_pct = max(1.0, round((0.5 * atr_f / ltp) * 100.0, 1) if ltp else 1.0)
    is_sub_noise = bool(risk_pct is not None and risk_pct < (min_stop_pct - 0.05))
    is_wide_tail = bool(risk_pct is not None and risk_pct > 4.0)
    stop_passed = bool(not is_sub_noise and not is_wide_tail)
    stop_reason = f"{risk_pct:.1f}%" if risk_pct is not None else "N/A"
    if is_sub_noise:
        stop_reason = f"{risk_pct:.1f}% (<{min_stop_pct:.1f}% Sub-Noise Floor)"
    elif is_wide_tail:
        stop_reason = f"{risk_pct:.1f}% (>4.0% Wide Tail)"

    hard_gates = [
        {"name": "Regime Permission", "passed": not is_defensive, "reason": state_code},
        {"name": "ORB Breakout", "passed": orb_passed, "reason": orb_status or "Near High"},
        {"name": "Volume Participation (>=1.0x TOD)", "passed": (rvol_val is not None and rvol_val >= 1.0), "reason": f"RVOL {rvol_val:.2f}x" if rvol_val is not None else "MISSING DATA"},
        {"name": "Stop Distance Collar (1.0% to 4.0%)", "passed": stop_passed, "reason": stop_reason},
        {"name": "10 EMA Stretch (<=3.0%)", "passed": stretch_passed, "reason": f"{stretch_pct:.1f}%" if stretch_pct is not None else "MISSING DATA"},
        {"name": "Gap Extension (<=2.5%)", "passed": (gap_ext_pct is not None and gap_ext_pct <= 2.5), "reason": f"{gap_ext_pct:.1f}%" if gap_ext_pct is not None else "MISSING DATA"},
        {"name": "Upper Wick Rejection (<=40%)", "passed": (upper_wick_pct is None or upper_wick_pct <= 40.0), "reason": f"{upper_wick_pct:.0f}%" if upper_wick_pct is not None else "N/A"}
    ]
    failed_hard_gates = [g["name"] for g in hard_gates if not g["passed"]]
    hard_gates_passed = (len(failed_hard_gates) == 0)

    pdh_passed = bool(
        (sc_data and pdh and (pdh_broken or (ltp and ltp > pdh)))
        or (quote_data and quote_data.get("prev_close") and ltp and ltp > quote_data["prev_close"])
    )
    is_coiled = bool((prev_range_ratio is not None and prev_range_ratio <= 0.75) or is_inside_day or is_narrow_prev)

    soft_scores = [
        {"name": "Strong Start (SS)", "passed": bool(is_ss)},
        {"name": "PDH Cleared", "passed": pdh_passed},
        {"name": "Surging Volume (>=1.5x TOD)", "passed": (rvol_val is not None and rvol_val >= 1.5)},
        {"name": "Tight Stop (<=3.0%)", "passed": (risk_pct is not None and risk_pct <= 3.0)},
        {"name": "Prime 10 EMA Coil (<=0.6%)", "passed": (stretch_pct is not None and stretch_pct <= 0.6)},
        {"name": "Prior Day Contraction (NR/Inside)", "passed": is_coiled},
        {"name": "Sector Group Momentum", "passed": (theme_cnt >= 2)}
    ]
    soft_score = sum(1 for s in soft_scores if s["passed"])
    soft_total = len(soft_scores)

    passed_count = sum(1 for c in checklist if c.get("passed"))
    total_count = len(checklist)

    return {
        "checklist": checklist,
        "warnings": warnings,
        "hard_gates": hard_gates,
        "hard_gates_passed": hard_gates_passed,
        "failed_hard_gates": failed_hard_gates,
        "soft_scores": soft_scores,
        "soft_score": soft_score,
        "soft_total": soft_total,
        "passed_count": passed_count,
        "total_count": total_count,
        "passed_rules": passed_count,
        "total_rules": total_count,
        "is_all_passed": hard_gates_passed and len(warnings) == 0,
        "scanner_signal": sc_data.get("signal") if sc_data else None
    }


def calculate_order_sizing(quote_data, mode_arg="mod", sl_mode="lod", **kwargs):
    """
    Calculates quantity, stop loss, exposure, risk parameters, and strategy checklist.
    Supports either quote dictionary or string symbol, with flexible size_mode/mode_arg keywords.
    """
    if "size_mode" in kwargs and (mode_arg == "mod" or not mode_arg):
        mode_arg = kwargs["size_mode"]
    if isinstance(quote_data, str):
        sym_s = quote_data.strip().upper()
        q, _ = fetch_live_quote(sym_s)
        quote_data = q if q else {"symbol": sym_s, "ltp": 100.0, "day_low": 98.0}

    symbol = quote_data.get("symbol", "")
    ltp = float(quote_data.get("ltp") or 0.0)
    day_low = float(quote_data.get("day_low") or (ltp * 0.985 if ltp > 0 else 0.0))

    base_size, mode_label = parse_size_mode(mode_arg)
    regime = kwargs.get("regime") or load_market_regime()
    regime_code = kwargs.get("regime_code") or regime.get("state_code") or regime.get("regime_code", "NORMAL")
    regime_label = kwargs.get("regime_label") or regime.get("state_label") or regime.get("regime_badge", "NORMAL")
    alloc_pct = kwargs.get("alloc_pct") if kwargs.get("alloc_pct") is not None else regime.get("swing_allocation_pct", 100)

    effective_size = base_size
    regime_note = ""
    if regime.get("regime_stale"):
        regime_note = (f"⚠️ STALE REGIME DATA ({regime.get('regime_source')} is {regime.get('regime_age_days')} days old) — "
                       f"allocation/permission below may be out of date. ")

    if str(sl_mode or "").lower() in ("regime", "reg"):
        cfg = load_config()
        multipliers = cfg.get("risk_parameters", {}).get("swing", {}).get("regime_multipliers", {})
        mult = multipliers.get(regime_code, 1.0)
        effective_size = int(base_size * mult)
        if mult < 1.0:
            regime_note = f"⚠️ Regime Multiplier ({mult}x applied due to {regime_code})"
        if effective_size < 25000:
            effective_size = 25000

    # P2 Volatility-Adaptive Stop Buffer (3m ATR)
    sc_data = get_symbol_scanner_data(symbol) or {}
    atr_val = quote_data.get("atr_3m") or quote_data.get("atr14") or sc_data.get("atr14")
    if atr_val and float(atr_val) > 0:
        atr_f = float(atr_val)
        atr_3m_approx = atr_f / 6.0 if atr_f > (ltp * 0.015) else atr_f
        adaptive_buf = max(1.0, round(atr_3m_approx * 0.25, 2))
    else:
        adaptive_buf = max(1.0, round(day_low * 0.0020, 2))

    buffer = max(1.0, round(max(adaptive_buf, day_low * 0.0015)))
    sl_price = round_to_clean_int(day_low - buffer)

    if sl_price >= ltp:
        sl_price = round_to_clean_int(ltp * 0.985)

    risk_per_share = round(ltp - sl_price, 2)
    risk_pct = round((risk_per_share / ltp) * 100, 2)

    # Volatility & Noise Floor Padding: Ensure stop distance is at least max(1.0%, 0.5x ATR14)
    atr_14_f = float(atr_val) if (atr_val and float(atr_val) > 0) else (ltp * 0.02)
    min_risk_dist = max(ltp * 0.010, 0.5 * atr_14_f)
    if risk_per_share < min_risk_dist:
        sl_price = round_to_clean_int(ltp - min_risk_dist)
        risk_per_share = round(ltp - sl_price, 2)
        risk_pct = round((risk_per_share / ltp) * 100, 2)
        regime_note += f" (SL padded to {risk_pct:.1f}% to clear microstructure noise)"

    if risk_pct > 4.0 and sl_mode.lower() in ("regime", "reg"):
        sl_price = round_to_clean_int(ltp * 0.975)
        risk_per_share = round(ltp - sl_price, 2)
        risk_pct = round((risk_per_share / ltp) * 100, 2)
        regime_note += " (SL capped at 2.5% to protect capital)"

    # P1 Risk-Normalized Sizing (Default Target: ₹1,000 or ₹2,000 INR Risk)
    m_clean = str(mode_arg).strip().lower()
    is_risk_norm = m_clean in ("r500", "risk500", "500", "r1k", "risk1k", "1k", "1k_risk", "r2k", "risk2k", "2k", "2k_risk", "mod", "default", "")

    if is_risk_norm:
        if m_clean in ("r500", "risk500", "500"):
            target_risk_inr = 500
        elif m_clean in ("r2k", "risk2k", "2k", "2k_risk"):
            target_risk_inr = 2000
        else:
            target_risk_inr = 1000  # Default: ₹1,000 Risk Target
        
        rps = max(0.25, risk_per_share)
        quantity = max(1, int(target_risk_inr // rps))
        actual_exposure = round(quantity * ltp, 2)
        total_risk_inr = round(risk_per_share * quantity, 2)
        mode_label = f"Risk-Normalized (₹{target_risk_inr:,} Target)"
    else:
        quantity = int(effective_size / ltp)
        if quantity == 0 and effective_size >= ltp:
            quantity = 1
        actual_exposure = round(quantity * ltp, 2)
        total_risk_inr = round(risk_per_share * quantity, 2)

    # P2.1 Sizing Adjustments by Market Regime:
    # - DEFENSIVE / WASHOUT (0% allocation): Capital preservation mode (New entries blocked)
    # - NEUTRAL (50% allocation / 0.5R): Exposure strictly capped to ₹50,000 max
    reg_clean = str(regime_code).upper()
    is_defensive = reg_clean in ("DEFENSIVE", "DEFENSIVE_WATERFALL", "CLIMAX", "WASHOUT") or alloc_pct == 0
    is_neutral = reg_clean in ("NEUTRAL", "CHOP") or (0 < alloc_pct <= 50)

    if is_defensive:
        quantity = 0
        actual_exposure = 0.0
        total_risk_inr = 0.0
        mode_label = f"{mode_label} [DEFENSIVE BLOCKED: 0% Allocation]"
        cap_msg = f"🛡️ Defensive Regime ({regime_code}): 0% swing allocation. Capital preservation active."
        regime_note = f"{regime_note} | {cap_msg}" if regime_note else cap_msg
    elif is_neutral:
        if actual_exposure > 50000:
            quantity = max(1, int(50000 // ltp))
            actual_exposure = round(quantity * ltp, 2)
            total_risk_inr = round(risk_per_share * quantity, 2)
            mode_label = f"{mode_label} [NEUTRAL CAP: ₹50k / 0.5R]"
            cap_msg = f"⚖️ Neutral Regime ({regime_code}): Exposure capped to ₹50,000 max (0.5R Conservative Sizing)"
            regime_note = f"{regime_note} | {cap_msg}" if regime_note else cap_msg

    # Dynamic "Risk-Free" Pyramiding Sizing (House Money Equation)
    holding_info = get_active_holding_info(symbol)
    pyramid_data = None
    if holding_info:
        h_qty = int(holding_info.get("qty", 0))
        h_entry = float(holding_info.get("entry_price") or 0.0)
        h_broker = holding_info.get("broker", "HOLDING")
        if h_entry > 0 and h_qty > 0 and ltp > h_entry:
            unrealized_pnl = round((ltp - h_entry) * h_qty, 2)
            max_risk_allowed = round(unrealized_pnl * 0.50, 2)
            sl_dist = max(1.0, ltp - sl_price)
            risk_free_qty = max(1, int(max_risk_allowed / sl_dist))

            if str(mode_arg).lower() in ("rf", "riskfree", "risk_free", "pyr_rf"):
                quantity = risk_free_qty
                effective_size = int(quantity * ltp)
                actual_exposure = round(quantity * ltp, 2)
                total_risk_inr = round(risk_per_share * quantity, 2)
                mode_label = f"Risk-Free Pyramid ({quantity} shs)"

            pyramid_data = {
                "holding_qty": h_qty,
                "holding_entry": h_entry,
                "holding_broker": h_broker,
                "unrealized_pnl": unrealized_pnl,
                "max_risk_allowed": max_risk_allowed,
                "risk_free_qty": risk_free_qty,
                "is_profitable": True
            }

    checklist_eval = evaluate_strategy_checklist(symbol, quote_data=quote_data, calc_data={
        "ltp": ltp,
        "day_low": day_low,
        "risk_pct": risk_pct
    })

    return {
        "symbol": symbol,
        "instrument_key": quote_data.get("instrument_key", ""),
        "ltp": ltp,
        "quantity": quantity,
        "mode_label": mode_label,
        "target_size": base_size,
        "actual_exposure": actual_exposure,
        "stop_loss": sl_price,
        "day_low": day_low,
        "risk_per_share": risk_per_share,
        "risk_pct": risk_pct,
        "total_risk_inr": total_risk_inr,
        "regime_code": regime_code,
        "regime_label": regime_label,
        "regime_note": regime_note,
        "sl_mode": sl_mode.upper(),
        "checklist": checklist_eval,
        "pyramid_data": pyramid_data
    }


# ---------------------------------------------------------
# Broker Placement Adapters
# ---------------------------------------------------------
def place_upstox_mtf_order(instrument_key, quantity, order_type="MARKET", price=0.0):
    """Submits MTF Order directly to Upstox API v2."""
    cfg = load_config()
    token = cfg.get("upstox", {}).get("access_token", "").strip()
    if not token:
        return False, "Upstox access token missing in config_credentials.json"

    url = "https://api.upstox.com/v2/order/place"
    market_open = is_market_open()
    payload = {
        "quantity": int(quantity),
        "product": "MTF",
        "validity": "DAY",
        "price": int(round_to_clean_int(price)) if order_type.upper() == "LIMIT" else 0,
        "tag": "JARVIS_MTF",
        "instrument_token": instrument_key,
        "order_type": order_type.upper(),
        "transaction_type": "BUY",
        "disclosed_quantity": 0,
        "trigger_price": 0,
        "is_amo": not market_open
    }

    req_data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=req_data, method="POST", headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "Jarvis-Order-Engine"
    })

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            if data.get("status") == "success":
                order_id = data.get("data", {}).get("order_id", "N/A")
                return True, order_id
            else:
                errors = data.get("errors", [])
                err_msg = errors[0].get("message") if errors else (data.get("message") or "Order placement failed")
                return False, err_msg
    except urllib.error.HTTPError as he:
        try:
            err_json = json.loads(he.read().decode())
            errors = err_json.get("errors", [])
            err_msg = errors[0].get("message") if errors else (err_json.get("message") or f"HTTP {he.code}: {he.reason}")
            return False, err_msg
        except Exception:
            return False, f"Upstox HTTP {he.code}: {he.reason}"
    except Exception as e:
        return False, f"Order error: {str(e)}"


def place_dhan_mtf_order(symbol, quantity, order_type="MARKET", price=0.0):
    """Submits MTF Order directly to DhanHQ API v2."""
    cfg = load_config()
    dhan = cfg.get("dhan", {})
    client_id = dhan.get("client_id", "").strip()
    token = dhan.get("access_token", "").strip()

    if not client_id or not token:
        return False, "Dhan client_id or access_token missing in config_credentials.json"

    sec_id = resolve_dhan_security_id(symbol)
    if not sec_id:
        return False, f"Could not map securityId for {symbol} in Dhan instrument master"

    market_open = is_market_open()
    url = "https://api.dhan.co/v2/orders"
    payload = {
        "dhanClientId": client_id,
        "transactionType": "BUY",
        "exchangeSegment": "NSE_EQ",
        "productType": "MTF",
        "orderType": order_type.upper(),
        "validity": "DAY",
        "securityId": str(sec_id),
        "quantity": int(quantity),
        "price": int(round_to_clean_int(price)) if order_type.upper() == "LIMIT" else 0,
        "triggerPrice": 0,
        "afterMarketOrder": not market_open
    }
    if not market_open:
        payload["amoTime"] = "OPEN"

    req_data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=req_data, method="POST", headers={
        "access-token": token,
        "client-id": client_id,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "Jarvis-Order-Engine"
    })

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            order_id = data.get("orderId")
            order_status = data.get("orderStatus", "SUBMITTED")
            if order_id:
                return True, f"{order_id} ({order_status})"
            err_msg = data.get("errorMessage") or data.get("message") or data.get("remarks") or "Order placement failed"
            return False, err_msg
    except urllib.error.HTTPError as he:
        try:
            err_json = json.loads(he.read().decode())
            err_msg = (
                err_json.get("errorMessage")
                or err_json.get("message")
                or err_json.get("remarks")
                or f"HTTP {he.code}: {he.reason}"
            )
            err_code = err_json.get("errorCode", "")
            if "Invalid IP" in err_msg or err_code == "DH-905":
                err_msg = (
                    f"DH-905 (Invalid IP): Dhan access token was generated before static IP ({SERVER_IP}) was registered. "
                    "Please generate a fresh token at web.dhan.co and paste it into Telegram (/dhan <TOKEN>)."
                )
            return False, err_msg
        except Exception:
            return False, f"Dhan HTTP {he.code}: {he.reason}"
    except Exception as e:
        return False, f"Dhan error: {str(e)}"


def place_zerodha_order(symbol, quantity, order_type="MARKET", product="CNC", price=0.0):
    """Submits Order directly to Zerodha Kite API."""
    cfg = load_config()
    kite = cfg.get("zerodha", {})
    api_key = kite.get("api_key", "").strip()
    token = kite.get("access_token", "").strip()

    if not api_key or not token:
        return False, "Zerodha api_key or access_token missing in config_credentials.json"

    url = "https://api.kite.trade/orders/regular"
    payload = {
        "tradingsymbol": symbol.upper(),
        "exchange": "NSE",
        "transaction_type": "BUY",
        "order_type": order_type.upper(),
        "quantity": int(quantity),
        "product": product.upper(),
        "validity": "DAY",
        "price": int(round_to_clean_int(price)) if order_type.upper() == "LIMIT" else 0,
        "tag": "JARVIS"
    }

    req_data = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(url, data=req_data, method="POST", headers={
        "X-Kite-Version": "3",
        "Authorization": f"token {api_key}:{token}",
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "Jarvis-Order-Engine"
    })

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            if data.get("status") == "success":
                order_id = data.get("data", {}).get("order_id", "N/A")
                return True, order_id
            return False, data.get("message", "Order placement failed")
    except urllib.error.HTTPError as he:
        try:
            err_json = json.loads(he.read().decode())
            return False, err_json.get("message", f"HTTP {he.code}: {he.reason}")
        except Exception:
            return False, f"Zerodha HTTP {he.code}: {he.reason}"
    except Exception as e:
        return False, f"Zerodha error: {str(e)}"


_ORDERS_LOG_LOCK = threading.RLock()


def log_executed_order(order_record):
    """Logs order record to orders_log.json for trade journal persistence."""
    with _ORDERS_LOG_LOCK:
        orders = []
        if ORDERS_LOG_FILE.is_file():
            try:
                with open(ORDERS_LOG_FILE, "r", encoding="utf-8") as f:
                    orders = json.load(f)
            except Exception as e:
                # NEVER overwrite an unreadable log with a one-row list (that destroyed the whole history before).
                # Park this record in a side file and leave the original untouched for inspection.
                print(f"Error reading orders_log.json ({e}); record saved to orders_log_recovery.jsonl instead")
                try:
                    with open(ORDERS_LOG_FILE.with_name("orders_log_recovery.jsonl"), "a", encoding="utf-8") as rf:
                        rf.write(json.dumps(order_record) + "\n")
                except Exception:
                    pass
                return

        orders.append(order_record)

        try:
            atomic_write_json(ORDERS_LOG_FILE, orders)
        except Exception as e:
            print(f"Error logging order: {e}")


def place_upstox_stop_loss_order(instrument_key, quantity, sl_price, product="MTF", transaction_type="SELL"):
    """Submits a hard Stop-Loss Limit order (SELL for long, BUY for short) directly to Upstox API v2."""
    cfg = load_config()
    token = cfg.get("upstox", {}).get("access_token", "").strip()
    if not token:
        return False, "Upstox access token missing in config_credentials.json"

    url = "https://api.upstox.com/v2/order/place"
    market_open = is_market_open()
    trigger_p = round_to_clean_int(sl_price)
    tt = transaction_type.upper()
    if tt == "SELL":
        # Limit buffer strictly rounded to integer below trigger
        limit_price = stop_limit_price(trigger_p, "SELL")
        if limit_price >= trigger_p:
            limit_price = max(1, trigger_p - 1)
    else:
        # BUY SL (for short positions): limit buffer above trigger
        limit_price = stop_limit_price(trigger_p, "BUY")
        if limit_price <= trigger_p:
            limit_price = trigger_p + 1

    payload = {
        "quantity": int(quantity),
        "product": product.upper(),
        "validity": "DAY",
        "price": int(limit_price),
        "tag": "JARVIS_SL",
        "instrument_token": instrument_key,
        "order_type": "SL",
        "transaction_type": tt,
        "disclosed_quantity": 0,
        "trigger_price": int(trigger_p),
        "is_amo": not market_open
    }

    req_data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=req_data, method="POST", headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "Jarvis-Order-Engine"
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            if data.get("status") == "success":
                oid = data.get("data", {}).get("order_id", "N/A")
                return True, oid
            errors = data.get("errors", [])
            err_msg = errors[0].get("message") if errors else (data.get("message") or "Upstox SL placement failed")
            return False, err_msg
    except urllib.error.HTTPError as he:
        try:
            err_json = json.loads(he.read().decode())
            errors = err_json.get("errors", [])
            err_msg = errors[0].get("message") if errors else (err_json.get("message") or f"HTTP {he.code}")
            return False, err_msg
        except Exception:
            return False, f"Upstox HTTP {he.code}: {he.reason}"
    except Exception as e:
        return False, f"Upstox SL error: {str(e)}"


def place_dhan_stop_loss_order(symbol, quantity, sl_price, product="MTF", transaction_type="SELL"):
    """Submits a hard Stop-Loss Limit order directly to DhanHQ API v2."""
    cfg = load_config()
    dhan = cfg.get("dhan", {})
    client_id = dhan.get("client_id", "").strip()
    token = dhan.get("access_token", "").strip()
    if not client_id or not token:
        return False, "Dhan credentials missing in config_credentials.json"

    sec_id = resolve_dhan_security_id(symbol)
    if not sec_id:
        return False, f"Could not map securityId for {symbol} on Dhan"

    market_open = is_market_open()
    trigger_p = round_to_clean_int(sl_price)
    tt = transaction_type.upper()
    if tt == "SELL":
        limit_price = stop_limit_price(trigger_p, "SELL")
        if limit_price >= trigger_p:
            limit_price = max(1, trigger_p - 1)
    else:
        limit_price = stop_limit_price(trigger_p, "BUY")
        if limit_price <= trigger_p:
            limit_price = trigger_p + 1

    url = "https://api.dhan.co/v2/orders"
    payload = {
        "dhanClientId": client_id,
        "transactionType": tt,
        "exchangeSegment": "NSE_EQ",
        "productType": product.upper(),
        "orderType": "STOP_LOSS",
        "validity": "DAY",
        "securityId": str(sec_id),
        "quantity": int(quantity),
        "price": int(limit_price),
        "triggerPrice": int(trigger_p),
        "afterMarketOrder": not market_open
    }
    if not market_open:
        payload["amoTime"] = "OPEN"

    req_data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=req_data, method="POST", headers={
        "access-token": token,
        "client-id": client_id,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "Jarvis-Order-Engine"
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            order_id = data.get("orderId")
            if order_id:
                return True, str(order_id)
            err_msg = data.get("errorMessage") or data.get("message") or "Dhan SL placement failed"
            return False, err_msg
    except Exception as e:
        return False, f"Dhan SL error: {str(e)}"


def place_zerodha_stop_loss_order(symbol, quantity, sl_price, product="CNC", transaction_type="SELL"):
    """Submits a hard Stop-Loss Limit order directly to Zerodha Kite API."""
    cfg = load_config()
    kite = cfg.get("zerodha", {})
    api_key = kite.get("api_key", "").strip()
    token = kite.get("access_token", "").strip()
    if not api_key or not token:
        return False, "Zerodha credentials missing in config_credentials.json"

    trigger_p = round_to_clean_int(sl_price)
    tt = transaction_type.upper()
    if tt == "SELL":
        limit_price = stop_limit_price(trigger_p, "SELL")
        if limit_price >= trigger_p:
            limit_price = max(1, trigger_p - 1)
    else:
        limit_price = stop_limit_price(trigger_p, "BUY")
        if limit_price <= trigger_p:
            limit_price = trigger_p + 1

    url = "https://api.kite.trade/orders/regular"
    payload = {
        "tradingsymbol": symbol.upper(),
        "exchange": "NSE",
        "transaction_type": tt,
        "order_type": "SL",
        "quantity": int(quantity),
        "product": product.upper(),
        "validity": "DAY",
        "price": int(limit_price),
        "trigger_price": int(trigger_p),
        "tag": "JARVIS_SL"
    }
    req_data = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(url, data=req_data, method="POST", headers={
        "X-Kite-Version": "3",
        "Authorization": f"token {api_key}:{token}",
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "Jarvis-Order-Engine"
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            if data.get("status") == "success":
                return True, data.get("data", {}).get("order_id", "N/A")
            return False, data.get("message", "Zerodha SL placement failed")
    except Exception as e:
        return False, f"Zerodha SL error: {str(e)}"


def place_broker_stop_loss(broker, symbol, quantity, sl_price, instrument_key=None, product="MTF", transaction_type="SELL"):
    """Dispatches hard Stop-Loss Limit order (SELL for long, BUY for short) to designated broker."""
    b = (broker or "").strip().lower()
    clean_sl = round_to_clean_int(sl_price)
    if b == "upstox":
        inst_key = instrument_key or resolve_instrument_key(symbol)
        if not inst_key:
            return False, f"Could not resolve instrument key for {symbol}"
        return place_upstox_stop_loss_order(inst_key, quantity, clean_sl, product=product, transaction_type=transaction_type)
    elif b == "dhan":
        return place_dhan_stop_loss_order(symbol, quantity, clean_sl, product=product, transaction_type=transaction_type)
    elif b == "zerodha":
        return place_zerodha_stop_loss_order(symbol, quantity, clean_sl, product="CNC", transaction_type=transaction_type)
    return False, f"Unsupported broker for Stop-Loss: {broker}"


# ---------------------------------------------------------
# Atomic Order Modification & Pending Order Queries (P1)
# ---------------------------------------------------------
def modify_upstox_stop_loss_order(order_id, quantity, trigger_price, limit_price):
    """Atomically modifies an existing pending Stop-Loss order on Upstox API v2."""
    cfg = load_config()
    token = cfg.get("upstox", {}).get("access_token", "").strip()
    if not token:
        return False, "Upstox access token missing"

    url = "https://api.upstox.com/v2/order/modify"
    payload = {
        "order_id": str(order_id),
        "quantity": int(quantity),
        "validity": "DAY",
        "price": int(round_to_clean_int(limit_price)),
        "order_type": "SL",
        "disclosed_quantity": 0,
        "trigger_price": int(round_to_clean_int(trigger_price))
    }

    req_data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=req_data, method="PUT", headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "Jarvis-Order-Engine"
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            if data.get("status") == "success":
                oid = data.get("data", {}).get("order_id", order_id)
                return True, oid
            errors = data.get("errors", [])
            err_msg = errors[0].get("message") if errors else (data.get("message") or "Upstox SL modification failed")
            return False, err_msg
    except urllib.error.HTTPError as he:
        try:
            err_json = json.loads(he.read().decode())
            errors = err_json.get("errors", [])
            err_msg = errors[0].get("message") if errors else (err_json.get("message") or f"HTTP {he.code}")
            return False, err_msg
        except Exception:
            return False, f"Upstox HTTP {he.code}: {he.reason}"
    except Exception as e:
        return False, f"Upstox modify SL error: {str(e)}"


def modify_dhan_stop_loss_order(order_id, quantity, trigger_price, limit_price):
    """Atomically modifies an existing pending Stop-Loss order on DhanHQ API v2."""
    cfg = load_config()
    dhan = cfg.get("dhan", {})
    client_id = dhan.get("client_id", "").strip()
    token = dhan.get("access_token", "").strip()
    if not client_id or not token:
        return False, "Dhan credentials missing"

    url = f"https://api.dhan.co/v2/orders/{order_id}"
    payload = {
        "orderId": str(order_id),
        "orderType": "STOP_LOSS",
        "legName": "ENTRY_LEG",
        "quantity": int(quantity),
        "price": int(round_to_clean_int(limit_price)),
        "triggerPrice": int(round_to_clean_int(trigger_price)),
        "disclosedQuantity": 0,
        "validity": "DAY"
    }

    req_data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=req_data, method="PUT", headers={
        "access-token": token,
        "client-id": client_id,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "Jarvis-Order-Engine"
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            ret_oid = data.get("orderId") or order_id
            if ret_oid and data.get("orderStatus") in ("TRANSIT", "PENDING", None):
                return True, str(ret_oid)
            err_msg = data.get("errorMessage") or data.get("remarks") or data.get("message") or "Dhan SL modify failed"
            return False, err_msg
    except Exception as e:
        return False, f"Dhan modify SL error: {str(e)}"


def modify_zerodha_stop_loss_order(order_id, quantity, trigger_price, limit_price):
    """Atomically modifies an existing pending Stop-Loss order on Zerodha Kite API."""
    cfg = load_config()
    kite = cfg.get("zerodha", {})
    api_key = kite.get("api_key", "").strip()
    token = kite.get("access_token", "").strip()
    if not api_key or not token:
        return False, "Zerodha credentials missing"

    url = f"https://api.kite.trade/orders/regular/{order_id}"
    payload = {
        "order_id": str(order_id),
        "quantity": int(quantity),
        "price": int(round_to_clean_int(limit_price)),
        "trigger_price": int(round_to_clean_int(trigger_price)),
        "order_type": "SL",
        "validity": "DAY"
    }
    req_data = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(url, data=req_data, method="PUT", headers={
        "X-Kite-Version": "3",
        "Authorization": f"token {api_key}:{token}",
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "Jarvis-Order-Engine"
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            if data.get("status") == "success":
                ret_oid = data.get("data", {}).get("order_id", order_id)
                return True, ret_oid
            return False, data.get("message", "Zerodha SL modify failed")
    except Exception as e:
        return False, f"Zerodha modify SL error: {str(e)}"


def modify_broker_stop_loss(broker, order_id, quantity, new_sl_price, transaction_type="SELL"):
    """Atomically modifies a pending Stop-Loss order on designated broker."""
    b = (broker or "").strip().lower()
    trigger_p = round_to_clean_int(new_sl_price)
    tt = transaction_type.upper()
    if tt == "SELL":
        limit_price = stop_limit_price(trigger_p, "SELL")
        if limit_price >= trigger_p:
            limit_price = max(1, trigger_p - 1)
    else:
        limit_price = stop_limit_price(trigger_p, "BUY")
        if limit_price <= trigger_p:
            limit_price = trigger_p + 1

    if b == "upstox":
        return modify_upstox_stop_loss_order(order_id, quantity, trigger_p, limit_price)
    elif b == "dhan":
        return modify_dhan_stop_loss_order(order_id, quantity, trigger_p, limit_price)
    elif b == "zerodha":
        return modify_zerodha_stop_loss_order(order_id, quantity, trigger_p, limit_price)
    return False, f"Unsupported broker for modify SL: {broker}"



# ---------------------------------------------------------
# Good-Till-Triggered (GTT / Forever Orders) Engine
# Permanent 1-Year Stop-Loss Protection (Zero Daily Expiry)
# ---------------------------------------------------------
def resolve_symbol_exchange(symbol, explicit_exchange=None):
    """
    Intelligently determines the primary trading exchange (NSE or BSE).
    1. Respects explicit exchange if passed (e.g. 'BSE' from live holding/position).
    2. Identifies securities exclusively traded on BSE (e.g. 'NSE' ticker).
    3. Defaults to 'NSE'.
    """
    if explicit_exchange and str(explicit_exchange).strip().upper() in ("BSE", "NSE"):
        return str(explicit_exchange).strip().upper()
    sym_u = (symbol or "").strip().upper()
    if sym_u in ("NSE", "BSE"):
        return "BSE"
    return "NSE"


def place_zerodha_gtt_stop_loss(symbol, quantity, sl_price, exchange=None, product="CNC", transaction_type="SELL"):
    """Submits a permanent 1-year GTT Stop-Loss trigger directly to Zerodha Kite API."""
    cfg = load_config()
    kite = cfg.get("zerodha", {})
    ak = kite.get("api_key", "").strip()
    tok = kite.get("access_token", "").strip()
    if not (ak and tok):
        return False, "Zerodha credentials missing in config_credentials.json"

    sym_u = (symbol or "").strip().upper()
    resolved_ex = resolve_symbol_exchange(sym_u, exchange)
    trigger_p = round_to_clean_int(sl_price)
    tt = transaction_type.upper()

    # Guard: prevent duplicate GTT triggers for the same scrip on Zerodha
    existing_gtt, _lk_err = _existing_gtt_strict(sym_u, "zerodha")
    if _lk_err:
        return False, _lk_err
    if existing_gtt and existing_gtt.get("order_id"):
        cancel_duplicate_gtts(existing_gtt)
        old_trig = float(existing_gtt.get("trigger_price") or 0)
        old_qty = int(existing_gtt.get("quantity") or 0)
        if tt == "SELL" and old_trig >= trigger_p:
            # Existing stop is already at/above the requested level. Keep the HIGHER trigger, but if it covers FEWER
            # shares than requested (pyramid add), widen coverage — otherwise the added shares have no stop.
            if int(quantity) > old_qty:
                ok, m_res = modify_zerodha_gtt_stop_loss(
                    existing_gtt["order_id"], sym_u, quantity, round_to_clean_int(old_trig),
                    exchange=resolved_ex, product=product, transaction_type=tt
                )
                if ok:
                    return True, str(m_res)
                return False, f"Existing GTT {existing_gtt['order_id']} quantity widen ({old_qty}->{int(quantity)}) failed: {m_res}"
            return True, str(existing_gtt["order_id"])  # real order id only (never a sentence)
        ok, m_res = modify_zerodha_gtt_stop_loss(
            existing_gtt["order_id"],
            sym_u,
            quantity,
            trigger_p,
            exchange=resolved_ex,
            product=product,
            transaction_type=tt
        )
        if ok:
            return True, str(m_res)
        return False, f"Existing GTT {existing_gtt['order_id']} modify failed: {m_res}"

    if tt == "SELL":
        limit_p = stop_limit_price(trigger_p, "SELL")
        if limit_p >= trigger_p:
            limit_p = max(1, trigger_p - 1)
    else:
        limit_p = stop_limit_price(trigger_p, "BUY")
        if limit_p <= trigger_p:
            limit_p = trigger_p + 1

    q, _ = fetch_live_quote(sym_u)
    ltp = float(q.get("ltp", 0) or 0) if q else 0.0
    if ltp <= trigger_p:
        try:
            req_h = urllib.request.Request("https://api.kite.trade/portfolio/holdings", headers={"X-Kite-Version": "3", "Authorization": f"token {ak}:{tok}"})
            with urllib.request.urlopen(req_h, timeout=5) as r:
                for h in json.loads(r.read().decode()).get("data", []):
                    if h.get("tradingsymbol") == sym_u and float(h.get("last_price", 0) or 0) > 0:
                        ltp = float(h["last_price"])
                        break
        except Exception:
            pass
    if ltp <= trigger_p:
        ltp = round(float(trigger_p) * 1.02, 2)

    condition = {
        "exchange": resolved_ex,
        "tradingsymbol": sym_u,
        "trigger_values": [int(trigger_p)],
        "last_price": float(ltp)
    }
    orders = [{
        "exchange": resolved_ex,
        "tradingsymbol": sym_u,
        "transaction_type": tt,
        "quantity": int(quantity),
        "order_type": "LIMIT",
        "product": product.upper(),
        "price": int(limit_p)
    }]

    payload = {
        "type": "single",
        "condition": json.dumps(condition),
        "orders": json.dumps(orders)
    }

    req_data = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request("https://api.kite.trade/gtt/triggers", data=req_data, method="POST", headers={
        "X-Kite-Version": "3",
        "Authorization": f"token {ak}:{tok}",
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "Jarvis-Order-Engine"
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            if data.get("status") == "success":
                trig_id = str(data.get("data", {}).get("trigger_id", "N/A"))
                return True, trig_id
            return False, data.get("message", "Zerodha GTT placement failed")
    except urllib.error.HTTPError as he:
        try:
            err_json = json.loads(he.read().decode())
            return False, err_json.get("message", f"HTTP {he.code}")
        except Exception:
            return False, f"Zerodha HTTP {he.code}: {he.reason}"
    except Exception as e:
        return False, f"Zerodha GTT error: {str(e)}"


def modify_zerodha_gtt_stop_loss(trigger_id, symbol, quantity, new_sl_price, exchange=None, product="CNC", transaction_type="SELL"):
    """Atomically modifies an existing GTT Stop-Loss trigger on Zerodha Kite API."""
    cfg = load_config()
    kite = cfg.get("zerodha", {})
    ak = kite.get("api_key", "").strip()
    tok = kite.get("access_token", "").strip()
    if not (ak and tok):
        return False, "Zerodha credentials missing"

    sym_u = (symbol or "").strip().upper()
    resolved_ex = resolve_symbol_exchange(sym_u, exchange)
    trigger_p = round_to_clean_int(new_sl_price)
    tt = transaction_type.upper()
    if tt == "SELL":
        limit_p = stop_limit_price(trigger_p, "SELL")
        if limit_p >= trigger_p:
            limit_p = max(1, trigger_p - 1)
    else:
        limit_p = stop_limit_price(trigger_p, "BUY")
        if limit_p <= trigger_p:
            limit_p = trigger_p + 1

    q, _ = fetch_live_quote(sym_u)
    ltp = float(q.get("ltp", 0) or 0) if q else 0.0
    if ltp <= trigger_p:
        try:
            req_h = urllib.request.Request("https://api.kite.trade/portfolio/holdings", headers={"X-Kite-Version": "3", "Authorization": f"token {ak}:{tok}"})
            with urllib.request.urlopen(req_h, timeout=5) as r:
                for h in json.loads(r.read().decode()).get("data", []):
                    if h.get("tradingsymbol") == sym_u and float(h.get("last_price", 0) or 0) > 0:
                        ltp = float(h["last_price"])
                        break
        except Exception:
            pass
    if ltp <= trigger_p:
        ltp = round(float(trigger_p) * 1.02, 2)

    condition = {
        "exchange": resolved_ex,
        "tradingsymbol": sym_u,
        "trigger_values": [int(trigger_p)],
        "last_price": float(ltp)
    }
    orders = [{
        "exchange": resolved_ex,
        "tradingsymbol": sym_u,
        "transaction_type": tt,
        "quantity": int(quantity),
        "order_type": "LIMIT",
        "product": product.upper(),
        "price": int(limit_p)
    }]

    payload = {
        "type": "single",
        "condition": json.dumps(condition),
        "orders": json.dumps(orders)
    }

    req_data = urllib.parse.urlencode(payload).encode("utf-8")
    req = urllib.request.Request(f"https://api.kite.trade/gtt/triggers/{trigger_id}", data=req_data, method="PUT", headers={
        "X-Kite-Version": "3",
        "Authorization": f"token {ak}:{tok}",
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "Jarvis-Order-Engine"
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            if data.get("status") == "success":
                ret_id = str(data.get("data", {}).get("trigger_id", trigger_id))
                return True, ret_id
            return False, data.get("message", "Zerodha GTT modify failed")
    except urllib.error.HTTPError as he:
        try:
            err_json = json.loads(he.read().decode())
            msg = err_json.get("message", f"HTTP {he.code}")
            if "no changes detected" in str(msg).lower():
                return True, str(trigger_id)
            return False, msg
        except Exception:
            return False, f"Zerodha HTTP {he.code}: {he.reason}"
    except Exception as e:
        return False, f"Zerodha GTT modify error: {str(e)}"


def cancel_zerodha_gtt_order(trigger_id):
    """Cancels an active GTT trigger on Zerodha Kite API."""
    cfg = load_config()
    kite = cfg.get("zerodha", {})
    ak = kite.get("api_key", "").strip()
    tok = kite.get("access_token", "").strip()
    if not (ak and tok):
        return False, "Zerodha credentials missing"

    req = urllib.request.Request(f"https://api.kite.trade/gtt/triggers/{trigger_id}", method="DELETE", headers={
        "X-Kite-Version": "3",
        "Authorization": f"token {ak}:{tok}",
        "User-Agent": "Jarvis-Order-Engine"
    })
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode())
            return (data.get("status") == "success"), str(trigger_id)
    except Exception as e:
        return False, str(e)


def place_dhan_forever_stop_loss(symbol, quantity, sl_price, product="MTF", transaction_type="SELL"):
    """Submits a permanent 1-year Forever Order (GTT) Stop-Loss directly to DhanHQ API v2."""
    cfg = load_config()
    dhan = cfg.get("dhan", {})
    cid = dhan.get("client_id", "").strip()
    tok = dhan.get("access_token", "").strip()
    if not (cid and tok):
        return False, "Dhan credentials missing in config_credentials.json"

    sym_u = (symbol or "").strip().upper()
    sec_id = resolve_dhan_security_id(sym_u)
    if not sec_id:
        return False, f"Could not map securityId for {sym_u} on Dhan"

    trigger_p = round_to_clean_int(sl_price)
    tt = transaction_type.upper()

    # Guard: prevent duplicate Forever Orders for the same scrip on Dhan
    existing_gtt, _lk_err = _existing_gtt_strict(sym_u, "dhan")
    if _lk_err:
        return False, _lk_err
    if existing_gtt and existing_gtt.get("order_id"):
        cancel_duplicate_gtts(existing_gtt)
        old_trig = float(existing_gtt.get("trigger_price") or 0)
        old_qty = int(existing_gtt.get("quantity") or 0)
        if tt == "SELL" and old_trig >= trigger_p:
            # Keep the HIGHER trigger; widen quantity if the existing stop covers fewer shares (pyramid add)
            if int(quantity) > old_qty:
                ok, m_res = modify_dhan_forever_stop_loss(
                    existing_gtt["order_id"], quantity, round_to_clean_int(old_trig), transaction_type=tt
                )
                if ok:
                    return True, str(m_res)
                return False, f"Existing Dhan Forever order {existing_gtt['order_id']} quantity widen ({old_qty}->{int(quantity)}) failed: {m_res}"
            return True, str(existing_gtt["order_id"])  # real order id only (never a sentence)
        ok, m_res = modify_dhan_forever_stop_loss(
            existing_gtt["order_id"],
            quantity,
            trigger_p,
            transaction_type=tt
        )
        if ok:
            return True, str(m_res)
        return False, f"Existing Dhan Forever order {existing_gtt['order_id']} modify failed: {m_res}"

    if tt == "SELL":
        limit_p = stop_limit_price(trigger_p, "SELL")
        if limit_p >= trigger_p:
            limit_p = max(1, trigger_p - 1)
    else:
        limit_p = stop_limit_price(trigger_p, "BUY")
        if limit_p <= trigger_p:
            limit_p = trigger_p + 1

    payload = {
        "dhanClientId": cid,
        "orderFlag": "SINGLE",
        "transactionType": tt,
        "exchangeSegment": "NSE_EQ",
        "productType": product.upper(),
        "orderType": "LIMIT",
        "validity": "DAY",
        "securityId": str(sec_id),
        "quantity": int(quantity),
        "price": int(limit_p),
        "triggerPrice": int(trigger_p)
    }

    req_data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request("https://api.dhan.co/v2/forever/orders", data=req_data, method="POST", headers={
        "access-token": tok,
        "client-id": cid,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "Jarvis-Order-Engine"
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            oid = data.get("orderId")
            if oid and data.get("orderStatus") in ("PENDING", "TRANSIT", "CONFIRMED", "ACTIVE"):
                return True, str(oid)
            err = data.get("errorMessage") or data.get("message") or "Dhan Forever Order failed"
            return False, err
    except urllib.error.HTTPError as he:
        try:
            err_json = json.loads(he.read().decode())
            return False, err_json.get("errorMessage") or err_json.get("message") or f"HTTP {he.code}"
        except Exception:
            return False, f"Dhan HTTP {he.code}: {he.reason}"
    except Exception as e:
        return False, f"Dhan Forever order error: {str(e)}"


def modify_dhan_forever_stop_loss(order_id, quantity, new_sl_price, transaction_type="SELL"):
    """Atomically modifies an existing Forever Order (GTT) on DhanHQ API v2."""
    cfg = load_config()
    dhan = cfg.get("dhan", {})
    cid = dhan.get("client_id", "").strip()
    tok = dhan.get("access_token", "").strip()
    if not (cid and tok):
        return False, "Dhan credentials missing"

    trigger_p = round_to_clean_int(new_sl_price)
    tt = transaction_type.upper()
    if tt == "SELL":
        limit_p = stop_limit_price(trigger_p, "SELL")
        if limit_p >= trigger_p:
            limit_p = max(1, trigger_p - 1)
    else:
        limit_p = stop_limit_price(trigger_p, "BUY")
        if limit_p <= trigger_p:
            limit_p = trigger_p + 1

    payload = {
        "dhanClientId": cid,
        "orderId": str(order_id),
        "orderFlag": "SINGLE",
        "legName": "STOP_LOSS_LEG",
        "orderType": "LIMIT",
        "transactionType": tt,
        "quantity": int(quantity),
        "price": int(limit_p),
        "triggerPrice": int(trigger_p),
        "disclosedQuantity": 0,
        "validity": "DAY"
    }

    req_data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(f"https://api.dhan.co/v2/forever/orders/{order_id}", data=req_data, method="PUT", headers={
        "access-token": tok,
        "client-id": cid,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "Jarvis-Order-Engine"
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            oid = data.get("orderId") or order_id
            if oid and data.get("orderStatus") in ("PENDING", "TRANSIT", "CONFIRMED", "ACTIVE", None):
                return True, str(oid)
            err = data.get("errorMessage") or data.get("message") or "Dhan Forever modify failed"
            return False, err
    except urllib.error.HTTPError as he:
        try:
            err_json = json.loads(he.read().decode())
            return False, err_json.get("errorMessage") or err_json.get("message") or f"HTTP {he.code}"
        except Exception:
            return False, f"Dhan HTTP {he.code}: {he.reason}"
    except Exception as e:
        return False, f"Dhan Forever modify error: {str(e)}"


def cancel_dhan_forever_order(order_id):
    """Cancels an active Forever Order (GTT) on DhanHQ API v2."""
    cfg = load_config()
    dhan = cfg.get("dhan", {})
    cid = dhan.get("client_id", "").strip()
    tok = dhan.get("access_token", "").strip()
    if not (cid and tok):
        return False, "Dhan credentials missing"

    req = urllib.request.Request(f"https://api.dhan.co/v2/forever/orders/{order_id}", method="DELETE", headers={
        "access-token": tok,
        "client-id": cid,
        "Accept": "application/json",
        "User-Agent": "Jarvis-Order-Engine"
    })
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode())
            return True, str(order_id)
    except Exception as e:
        return False, str(e)


_GTT_WIDEN_IN_PROGRESS = set()  # symbols currently widening an Upstox GTT (prevents place<->modify recursion)


def place_upstox_gtt_stop_loss(instrument_key, quantity, sl_price, product="MTF", transaction_type="SELL", symbol=None):
    """Submits a permanent 1-year GTT Stop-Loss directly to Upstox API v3."""
    cfg = load_config()
    tok = cfg.get("upstox", {}).get("access_token", "").strip()
    if not tok:
        return False, "Upstox access token missing"

    trigger_p = round_to_clean_int(sl_price)
    tt = transaction_type.upper()
    trig_type = "BELOW" if tt == "SELL" else "ABOVE"
    prod_code = "D" if product.upper() in ("CNC", "DELIVERY", "D") else "MTF"

    # Guard: prevent duplicate GTT triggers for the same scrip on Upstox
    if symbol:
        existing_gtt, _lk_err = _existing_gtt_strict(symbol, "upstox")
        if _lk_err:
            return False, _lk_err
        if existing_gtt and existing_gtt.get("order_id"):
            cancel_duplicate_gtts(existing_gtt)
            old_trig = float(existing_gtt.get("trigger_price") or 0)
            old_qty = int(existing_gtt.get("quantity") or 0)
            if tt == "SELL" and old_trig >= trigger_p:
                # Keep the HIGHER trigger; widen quantity if the existing stop covers fewer shares (pyramid add)
                if int(quantity) > old_qty:
                    # Re-entrancy guard: modify's cancel+place fallback calls back into this function
                    guard_key = (symbol or instrument_key or "").upper()
                    if guard_key in _GTT_WIDEN_IN_PROGRESS:
                        return True, str(existing_gtt["order_id"])
                    _GTT_WIDEN_IN_PROGRESS.add(guard_key)
                    try:
                        return modify_upstox_gtt_stop_loss(
                            existing_gtt["order_id"], quantity, round_to_clean_int(old_trig),
                            symbol=symbol, instrument_key=instrument_key, product=product, transaction_type=tt
                        )
                    finally:
                        _GTT_WIDEN_IN_PROGRESS.discard(guard_key)
                return True, str(existing_gtt["order_id"])  # real order id only (never a sentence)
            cancel_upstox_gtt_order(existing_gtt["order_id"])

    payload = {
        "type": "SINGLE",
        "quantity": int(quantity),
        "product": prod_code,
        "rules": [
            {
                "strategy": "ENTRY",
                "trigger_type": trig_type,
                "trigger_price": int(trigger_p)
            }
        ],
        "instrument_token": instrument_key,
        "transaction_type": tt
    }

    req_data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request("https://api.upstox.com/v3/order/gtt/place", data=req_data, method="POST", headers={
        "Authorization": f"Bearer {tok}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "Jarvis-Order-Engine"
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            if data.get("status") == "success":
                gtt_id = data.get("data", {}).get("gtt_order_id", "N/A")
                return True, str(gtt_id)
            errors = data.get("errors", [])
            err_msg = errors[0].get("message") if errors else (data.get("message") or "Upstox GTT placement failed")
            return False, err_msg
    except Exception as e:
        return False, f"Upstox GTT error: {str(e)}"


def cancel_upstox_gtt_order(gtt_id):
    """Cancels an active GTT order on Upstox API v3."""
    cfg = load_config()
    tok = cfg.get("upstox", {}).get("access_token", "").strip()
    if not tok:
        return False, "Upstox token missing"

    req = urllib.request.Request(f"https://api.upstox.com/v3/order/gtt/cancel/{gtt_id}", method="DELETE", headers={
        "Authorization": f"Bearer {tok}",
        "Accept": "application/json",
        "User-Agent": "Jarvis-Order-Engine"
    })
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode())
            return (data.get("status") == "success"), str(gtt_id)
    except Exception as e:
        return False, str(e)


def modify_upstox_gtt_stop_loss(gtt_id, quantity, new_sl_price, symbol=None, instrument_key=None, product="MTF", transaction_type="SELL"):
    """
    Modifies an active Upstox v3 GTT Stop-Loss order.
    Attempts PUT /v3/order/gtt/modify; if unsuccessful or rejected, automatically falls back
    to atomic replacement (cancel old GTT + place new higher GTT) to ensure the position is never left unprotected.
    """
    cfg = load_config()
    tok = cfg.get("upstox", {}).get("access_token", "").strip()
    if not tok:
        return False, "Upstox access token missing"

    clean_sl = round_to_clean_int(new_sl_price)
    tt = transaction_type.upper()
    trig_type = "BELOW" if tt == "SELL" else "ABOVE"
    prod_code = "D" if product.upper() in ("CNC", "DELIVERY", "D") else "MTF"

    # Attempt 1: Native Upstox API v3 GTT modify endpoint
    try:
        payload = {
            "gtt_order_id": str(gtt_id),
            "type": "SINGLE",
            "quantity": int(quantity),
            "rules": [
                {
                    "strategy": "ENTRY",
                    "trigger_type": trig_type,
                    "trigger_price": int(clean_sl)
                }
            ]
        }
        req_data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request("https://api.upstox.com/v3/order/gtt/modify", data=req_data, method="PUT", headers={
            "Authorization": f"Bearer {tok}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Jarvis-Order-Engine"
        })
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            if data.get("status") == "success":
                mod_id = data.get("data", {}).get("gtt_order_id", str(gtt_id))
                return True, str(mod_id)
    except Exception:
        pass

    # Attempt 2: Atomic cancel and place new GTT
    inst_k = instrument_key or (resolve_instrument_key(symbol) if symbol else None)
    if not inst_k and symbol:
        inst_k = resolve_instrument_key(symbol)

    if inst_k:
        cancel_upstox_gtt_order(gtt_id)
        time.sleep(0.3)
        return place_upstox_gtt_stop_loss(inst_k, quantity, clean_sl, product=prod_code, transaction_type=tt, symbol=symbol)

    return False, f"Upstox GTT modify failed and missing instrument key for fallback ({symbol or gtt_id})"


def place_broker_gtt_stop_loss(broker, symbol, quantity, sl_price, instrument_key=None, product="MTF", transaction_type="SELL", exchange="NSE"):
    """Unified dispatcher: submits a permanent 1-year GTT Stop-Loss to designated broker."""
    b = (broker or "").strip().lower()
    clean_sl = round_to_clean_int(sl_price)
    if b == "zerodha":
        return place_zerodha_gtt_stop_loss(symbol, quantity, clean_sl, exchange=exchange, product="CNC" if product.upper() in ("CNC", "DELIVERY") else "MTF", transaction_type=transaction_type)
    elif b == "dhan":
        return place_dhan_forever_stop_loss(symbol, quantity, clean_sl, product=product, transaction_type=transaction_type)
    elif b == "upstox":
        inst_k = instrument_key or resolve_instrument_key(symbol)
        if not inst_k:
            return False, f"Could not resolve instrument key for {symbol}"
        return place_upstox_gtt_stop_loss(inst_k, quantity, clean_sl, product=product, transaction_type=transaction_type, symbol=symbol)
    return False, f"Unsupported broker for GTT: {broker}"


def modify_broker_gtt_stop_loss(broker, order_id, quantity, new_sl_price, symbol=None, transaction_type="SELL", exchange="NSE", product="CNC"):
    """Unified dispatcher: atomically modifies an existing GTT Stop-Loss on designated broker."""
    b = (broker or "").strip().lower()
    clean_sl = round_to_clean_int(new_sl_price)
    if b == "zerodha":
        return modify_zerodha_gtt_stop_loss(order_id, symbol or "", quantity, clean_sl, exchange=exchange, product=product, transaction_type=transaction_type)
    elif b == "dhan":
        return modify_dhan_forever_stop_loss(order_id, quantity, clean_sl, transaction_type=transaction_type)
    elif b == "upstox":
        return modify_upstox_gtt_stop_loss(order_id, quantity, clean_sl, symbol=symbol, product=product, transaction_type=transaction_type)
    return False, f"Unsupported broker for modify GTT: {broker}"


def cancel_broker_gtt_order(broker, order_id):
    """Unified dispatcher: cancels an active GTT order on designated broker."""
    b = (broker or "").strip().lower()
    if b == "zerodha":
        return cancel_zerodha_gtt_order(order_id)
    elif b == "dhan":
        return cancel_dhan_forever_order(order_id)
    elif b == "upstox":
        return cancel_upstox_gtt_order(order_id)
    return False, f"Unsupported broker: {broker}"


def resolve_instrument_key(symbol):
    """Upstox instrument key (e.g. NSE_EQ|INE...) for a symbol, or None. (Was referenced but never defined.)"""
    sym = (symbol or "").strip().upper()
    if not sym:
        return None
    try:
        from upstox_tablet_scanner import get_instrument_key
        k = get_instrument_key(sym)
        if k:
            return k
    except Exception:
        pass
    try:
        q, _ = fetch_live_quote(sym)
        if q and q.get("instrument_key"):
            return q["instrument_key"]
    except Exception:
        pass
    return None


def _symbol_matches(sym, *candidates):
    """EXACT symbol match (optionally with the '-EQ' series suffix). Substring matching made 'BEL' match 'BELRISE'
    and let one stock's stop be modified/cancelled using another stock's order."""
    s = (sym or "").strip().upper()
    if not s:
        return False
    for c in candidates:
        cu = str(c or "").strip().upper()
        if cu and (cu == s or cu == s + "-EQ"):
            return True
    return False


class GttLookupError(Exception):
    """The broker's stop-order list could not be read (so 'no stop found' cannot be trusted)."""


def list_pending_gtt_orders(symbol, broker=None, strict=False):
    """
    ALL active SELL stop triggers for `symbol` (Zerodha GTT, Dhan Forever, Upstox v3 GTT), exact-symbol matched.
    strict=True raises GttLookupError when the broker list cannot be read (after one retry) instead of silently
    returning [] — callers that are about to PLACE a stop must not treat an API failure as "no stop exists".
    """
    sym_u = (symbol or "").strip().upper()
    cfg = load_config()
    brokers_to_check = [broker.lower()] if broker else ["zerodha", "dhan", "upstox"]
    found = []
    errors = []

    def _get(url, headers):
        last = None
        for attempt in range(2):
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=6) as resp:
                    return json.loads(resp.read().decode())
            except Exception as e:
                last = e
                time.sleep(0.4)
        raise last

    for b in brokers_to_check:
        try:
            if b == "zerodha":
                kite = cfg.get("zerodha", {})
                ak = kite.get("api_key", "").strip()
                tok = kite.get("access_token", "").strip()
                if not (ak and tok):
                    continue
                d = _get("https://api.kite.trade/gtt/triggers", {
                    "X-Kite-Version": "3", "Authorization": f"token {ak}:{tok}", "Accept": "application/json"})
                for trig in d.get("data", []):
                    if str(trig.get("status", "")).lower() != "active":
                        continue
                    cond = trig.get("condition", {})
                    if sym_u and not _symbol_matches(sym_u, cond.get("tradingsymbol")):
                        continue
                    ords = trig.get("orders", [])
                    tx_type = str(ords[0].get("transaction_type", "SELL")).upper() if ords else "SELL"
                    if tx_type != "SELL":
                        continue
                    trig_vals = cond.get("trigger_values", [])
                    found.append({
                        "order_id": str(trig.get("id")),
                        "symbol": str(cond.get("tradingsymbol", "")).upper(),
                        "broker": "ZERODHA",
                        "quantity": int(ords[0].get("quantity", 0)) if ords else 0,
                        "trigger_price": float(trig_vals[0]) if trig_vals else 0.0,
                        "price": float(ords[0].get("price", 0.0)) if ords else 0.0,
                        "transaction_type": tx_type,
                        "exchange": str(cond.get("exchange", "NSE")).upper(),
                        "product": str(ords[0].get("product", "CNC")).upper() if ords else "CNC",
                        "status": "ACTIVE_GTT", "order_type": "GTT", "is_gtt": True
                    })

            elif b == "dhan":
                dhan = cfg.get("dhan", {})
                cid = dhan.get("client_id", "").strip()
                tok = dhan.get("access_token", "").strip()
                if not (cid and tok):
                    continue
                sec_id = str(resolve_dhan_security_id(sym_u) or "")
                d = _get("https://api.dhan.co/v2/forever/orders", {
                    "access-token": tok, "client-id": cid, "Accept": "application/json"})
                for it in (d if isinstance(d, list) else []):
                    if str(it.get("orderStatus", "")).upper() not in ("TRANSIT", "PENDING", "ACTIVE", "CONFIRMED"):
                        continue
                    if str(it.get("transactionType", "SELL")).upper() != "SELL":
                        continue
                    if str(it.get("legName", "")).upper() == "TARGET_LEG":
                        continue
                    sid_ok = bool(sec_id) and str(it.get("securityId", "")) == sec_id
                    if sym_u and not (sid_ok or _symbol_matches(sym_u, it.get("tradingSymbol"))):
                        continue
                    found.append({
                        "order_id": str(it.get("orderId")),
                        "symbol": str(it.get("tradingSymbol", "")).upper(),
                        "broker": "DHAN",
                        "quantity": int(it.get("quantity", 0)),
                        "trigger_price": float(it.get("triggerPrice", 0) or 0),
                        "price": float(it.get("price", 0) or 0),
                        "transaction_type": "SELL",
                        "status": "ACTIVE_GTT", "order_type": "FOREVER_GTT", "is_gtt": True
                    })

            elif b == "upstox":
                tok = cfg.get("upstox", {}).get("access_token", "").strip()
                if not tok:
                    continue
                d = _get("https://api.upstox.com/v3/order/gtt", {
                    "Authorization": f"Bearer {tok}", "Accept": "application/json", "User-Agent": "Jarvis-Order-Engine"})
                inst_key = None
                for it in d.get("data", []):
                    if str(it.get("status", "")).upper() not in ("ACTIVE", "OPEN", "TRIGGER_PENDING"):
                        continue
                    if str(it.get("transaction_type", "SELL")).upper() != "SELL":
                        continue
                    ts = it.get("trading_symbol")
                    if not sym_u:
                        match = True
                    elif ts:
                        match = _symbol_matches(sym_u, ts)
                    else:  # response without trading_symbol: compare the exact instrument key instead
                        if inst_key is None:
                            inst_key = str(resolve_instrument_key(sym_u) or "").upper() or ""
                        match = bool(inst_key) and str(it.get("instrument_token", "")).upper() == inst_key
                    if not match:
                        continue
                    rules = it.get("rules", [])
                    trig_p = rules[0].get("trigger_price", 0.0) if rules else 0.0
                    found.append({
                        "order_id": str(it.get("gtt_order_id", it.get("order_id", ""))),
                        "symbol": str(ts or "").upper(),
                        "broker": "UPSTOX",
                        "quantity": int(it.get("quantity", 0)),
                        "trigger_price": float(trig_p),
                        "price": float(it.get("price", trig_p)),
                        "transaction_type": "SELL",
                        "status": "ACTIVE_GTT", "order_type": "GTT", "is_gtt": True
                    })
        except Exception as e:
            errors.append(f"{b}: {e}")

    if errors and strict:
        raise GttLookupError("; ".join(errors))
    return found


def get_pending_gtt_order(symbol, broker=None, strict=False):
    """
    Best active stop trigger for `symbol` (the HIGHEST trigger when several exist), with any additional
    triggers listed under "duplicates" so callers can clean them up. None when there is no active stop.
    """
    found = list_pending_gtt_orders(symbol, broker=broker, strict=strict)
    if not found:
        return None
    found.sort(key=lambda o: (o["trigger_price"], int("".join(ch for ch in str(o["order_id"]) if ch.isdigit()) or 0)), reverse=True)
    best = dict(found[0])
    best["duplicates"] = [{"order_id": o["order_id"], "broker": o["broker"], "quantity": o["quantity"],
                           "trigger_price": o["trigger_price"]} for o in found[1:]]
    best["total_gtt_quantity"] = sum(int(o["quantity"]) for o in found)
    return best


def _existing_gtt_strict(symbol, broker):
    """(existing_gtt, error). error is set when the broker's stop list could not be read."""
    try:
        return get_pending_gtt_order(symbol, broker=broker, strict=True), None
    except GttLookupError as e:
        return None, f"Could not read existing {broker} stop orders ({e}); not placing a new stop to avoid creating a duplicate."


def cancel_duplicate_gtts(existing):
    """Cancels the extra stop triggers listed in existing['duplicates'] (keeps the best one). Returns cancelled ids."""
    cancelled = []
    for dup in (existing or {}).get("duplicates") or []:
        try:
            ok, _ = cancel_broker_gtt_order(dup.get("broker") or existing.get("broker"), dup["order_id"])
            if ok:
                cancelled.append(dup["order_id"])
        except Exception:
            pass
    return cancelled


def ensure_stop_quantity(existing, qty, product="CNC", symbol=None):
    """
    Makes the (single) active GTT stop cover exactly `qty` shares at its current trigger: shrinks an over-sized
    stop (would sell shares we no longer hold) or widens an under-sized one. Returns (changed, message).
    """
    if not existing or not existing.get("is_gtt") or int(qty) <= 0:
        return False, "no GTT to resize"
    if int(existing.get("quantity") or 0) == int(qty):
        return False, "already exact"
    ok, res = modify_broker_gtt_stop_loss(
        broker=existing["broker"], order_id=existing["order_id"], quantity=int(qty),
        new_sl_price=existing["trigger_price"], symbol=symbol, transaction_type="SELL",
        exchange=existing.get("exchange") or "NSE", product=existing.get("product") or product)
    return bool(ok), str(res)


def get_pending_stop_loss_order(symbol, broker=None, strict=False):
    """
    Inspects live broker stop-loss protection for the given symbol.
    Checks permanent GTT triggers FIRST (Zerodha GTT, Dhan Forever Orders, Upstox GTT).
    Falls back to regular exchange DAY orders if no GTT trigger is found.
    strict=True raises GttLookupError if the GTT list cannot be read (so callers do not mistake an API failure
    for "no stop exists" and place a duplicate).
    """
    sym_u = (symbol or "").strip().upper()

    # 1. Check GTT first (permanent 1-year broker-level stop loss)
    gtt = get_pending_gtt_order(sym_u, broker=broker, strict=strict)
    if gtt:
        return gtt

    # 2. Fall back to regular exchange DAY orderbook
    cfg = load_config()
    brokers_to_check = [broker.lower()] if broker else ["upstox", "dhan", "zerodha"]

    for b in brokers_to_check:
        try:
            if b == "upstox":
                token = cfg.get("upstox", {}).get("access_token", "").strip()
                if not token:
                    continue
                url = "https://api.upstox.com/v2/order/retrieve-all"
                req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
                with urllib.request.urlopen(req, timeout=8) as resp:
                    d = json.loads(resp.read().decode())
                    for ord_item in d.get("data", []):
                        st = str(ord_item.get("status", "")).lower()
                        ot = str(ord_item.get("order_type", "")).upper()
                        if st in ("trigger pending", "open", "put order req received") and ot in ("SL", "SL-M"):
                            inst = str(ord_item.get("instrument_token", "")).upper()
                            trad_sym = str(ord_item.get("trading_symbol", "")).upper()
                            if str(ord_item.get("transaction_type", "SELL")).upper() != "SELL":
                                continue
                            if _symbol_matches(sym_u, trad_sym) or (not trad_sym and inst and inst == str(resolve_instrument_key(sym_u) or "").upper()):
                                return {
                                    "order_id": str(ord_item.get("order_id")),
                                    "broker": "UPSTOX",
                                    "quantity": int(ord_item.get("quantity", 0)),
                                    "trigger_price": float(ord_item.get("trigger_price", 0) or 0),
                                    "price": float(ord_item.get("price", 0) or 0),
                                    "order_type": ot,
                                    "transaction_type": str(ord_item.get("transaction_type", "SELL")).upper(),
                                    "status": st
                                }

            elif b == "dhan":
                dhan = cfg.get("dhan", {})
                cid = dhan.get("client_id", "").strip()
                token = dhan.get("access_token", "").strip()
                sec_id = str(resolve_dhan_security_id(sym_u) or "")
                if not (cid and token):
                    continue
                url = "https://api.dhan.co/v2/orders"
                req = urllib.request.Request(url, headers={"access-token": token, "client-id": cid, "Accept": "application/json"})
                with urllib.request.urlopen(req, timeout=8) as resp:
                    d = json.loads(resp.read().decode())
                    if isinstance(d, list):
                        for ord_item in d:
                            st = str(ord_item.get("orderStatus", "")).upper()
                            ot = str(ord_item.get("orderType", "")).upper()
                            sid = str(ord_item.get("securityId", ""))
                            trad_sym = str(ord_item.get("tradingSymbol", "")).upper()
                            if st in ("TRANSIT", "PENDING", "TRIGGER_PENDING") and ot in ("STOP_LOSS", "SL", "STOP_LOSS_MARKET") \
                                    and str(ord_item.get("transactionType", "SELL")).upper() == "SELL":
                                if (sec_id and sid == sec_id) or _symbol_matches(sym_u, trad_sym):
                                    return {
                                        "order_id": str(ord_item.get("orderId")),
                                        "broker": "DHAN",
                                        "quantity": int(ord_item.get("quantity", 0)),
                                        "trigger_price": float(ord_item.get("triggerPrice", 0) or 0),
                                        "price": float(ord_item.get("price", 0) or 0),
                                        "order_type": ot,
                                        "transaction_type": str(ord_item.get("transactionType", "SELL")).upper(),
                                        "status": st
                                    }

            elif b == "zerodha":
                kite = cfg.get("zerodha", {})
                ak = kite.get("api_key", "").strip()
                token = kite.get("access_token", "").strip()
                if not (ak and token):
                    continue
                url = "https://api.kite.trade/orders"
                req = urllib.request.Request(url, headers={
                    "X-Kite-Version": "3",
                    "Authorization": f"token {ak}:{token}",
                    "Accept": "application/json"
                })
                with urllib.request.urlopen(req, timeout=8) as resp:
                    d = json.loads(resp.read().decode())
                    orders = d.get("data", [])
                    for ord_item in orders:
                        st = str(ord_item.get("status", "")).upper()
                        ot = str(ord_item.get("order_type", "")).upper()
                        ts = str(ord_item.get("tradingsymbol", "")).upper()
                        if st in ("TRIGGER PENDING", "OPEN") and ot in ("SL", "SL-M") \
                                and str(ord_item.get("transaction_type", "SELL")).upper() == "SELL":
                            if _symbol_matches(sym_u, ts):
                                return {
                                    "order_id": str(ord_item.get("order_id")),
                                    "broker": "ZERODHA",
                                    "quantity": int(ord_item.get("quantity", 0)),
                                    "trigger_price": float(ord_item.get("trigger_price", 0) or 0),
                                    "price": float(ord_item.get("price", 0) or 0),
                                    "order_type": ot,
                                    "transaction_type": str(ord_item.get("transaction_type", "SELL")).upper(),
                                    "status": st
                                }
        except Exception:
            pass
    return None


def cancel_broker_order(broker, order_id):
    """Cancels a pending order on the designated broker."""
    b = (broker or "").strip().lower()
    cfg = load_config()
    try:
        if b == "upstox":
            token = cfg.get("upstox", {}).get("access_token", "").strip()
            if not token:
                return False, "Upstox token missing"
            url = f"https://api.upstox.com/v2/order/cancel?order_id={order_id}"
            req = urllib.request.Request(url, method="DELETE", headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json"
            })
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode())
                return (data.get("status") == "success"), data.get("data", {}).get("order_id", order_id)

        elif b == "dhan":
            dhan = cfg.get("dhan", {})
            cid = dhan.get("client_id", "").strip()
            token = dhan.get("access_token", "").strip()
            if not cid or not token:
                return False, "Dhan credentials missing"
            url = f"https://api.dhan.co/v2/orders/{order_id}"
            req = urllib.request.Request(url, method="DELETE", headers={
                "access-token": token,
                "client-id": cid,
                "Accept": "application/json"
            })
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode())
                return True, data.get("orderId", order_id)

        elif b == "zerodha":
            kite = cfg.get("zerodha", {})
            ak = kite.get("api_key", "").strip()
            token = kite.get("access_token", "").strip()
            if not ak or not token:
                return False, "Zerodha credentials missing"
            url = f"https://api.kite.trade/orders/regular/{order_id}"
            req = urllib.request.Request(url, method="DELETE", headers={
                "X-Kite-Version": "3",
                "Authorization": f"token {ak}:{token}"
            })
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode())
                return (data.get("status") == "success"), data.get("data", {}).get("order_id", order_id)
    except Exception as e:
        return False, str(e)
    return False, f"Unsupported broker: {broker}"


def cancel_symbol_stop_loss(symbol, broker=None, exclude_order_ids=None):
    """
    Cancels the pending STOP orders (GTT/Forever triggers and regular SL/SL-M orders) for `symbol` on `broker`.
      - symbol matching is EXACT (substring matching used to cancel other stocks' stops);
      - only stop-type orders are touched — never plain SELL orders, so the exit order that was just placed
        (which sits as TRANSIT/PENDING for a moment) is not cancelled by its own clean-up;
      - `exclude_order_ids` protects specific orders (e.g. the exit order itself);
      - every active GTT for the symbol is cancelled (duplicates included), not just one.
    Returns the list of cancelled ids.
    """
    sym_u = (symbol or "").strip().upper()
    cfg = load_config()
    target_broker = (broker or get_default_broker()).strip().lower()
    exclude = set(str(x).split()[0] for x in (exclude_order_ids or []))
    cancelled = []

    # 0. Cancel EVERY active GTT trigger for this symbol (duplicates included)
    try:
        for g in list_pending_gtt_orders(sym_u, broker=target_broker):
            if str(g["order_id"]) in exclude:
                continue
            ok_gtt, gtt_oid = cancel_broker_gtt_order(g.get("broker", target_broker).lower(), g["order_id"])
            if ok_gtt:
                cancelled.append(f"GTT:{gtt_oid}")
    except Exception:
        pass

    # 1. Mark recorded SL order ids for this symbol/broker as cancelled in orders_log.json (atomic, locked)
    try:
        with _ORDERS_LOG_LOCK:
            if ORDERS_LOG_FILE.is_file():
                with open(ORDERS_LOG_FILE, "r", encoding="utf-8") as f:
                    orders = json.load(f)
                updated = False
                for o in orders:
                    if str(o.get("symbol", "")).upper() != sym_u or not o.get("sl_order_id"):
                        continue
                    if str(o.get("broker", "")).lower() != target_broker:
                        continue
                    if str(o.get("sl_status", "")).upper() not in ("PLACED", "PENDING"):
                        continue
                    sl_oid = str(o["sl_order_id"]).split()[0]
                    if sl_oid in exclude:
                        continue
                    gtt_done = f"GTT:{sl_oid}" in cancelled
                    ok = gtt_done
                    if not ok:
                        ok, _ = cancel_broker_order(target_broker, sl_oid)
                        if ok:
                            cancelled.append(sl_oid)
                    if ok:
                        o["sl_status"] = "CANCELLED"
                        updated = True
                if updated:
                    atomic_write_json(ORDERS_LOG_FILE, orders)
    except Exception:
        pass

    # 2. Dangling regular STOP orders in the broker order book (exact symbol, stop order types only)
    try:
        if target_broker == "upstox":
            token = cfg.get("upstox", {}).get("access_token", "").strip()
            if token:
                req = urllib.request.Request("https://api.upstox.com/v2/order/retrieve-all", headers={
                    "Authorization": f"Bearer {token}", "Accept": "application/json", "User-Agent": "Jarvis-Order-Engine"})
                with urllib.request.urlopen(req, timeout=8) as resp:
                    d = json.loads(resp.read().decode())
                inst_key = None
                for it in d.get("data", []):
                    st = str(it.get("status", "")).lower()
                    if st not in ("trigger pending", "open", "put order req received"):
                        continue
                    if str(it.get("transaction_type", "")).upper() != "SELL" or str(it.get("order_type", "")).upper() not in ("SL", "SL-M"):
                        continue
                    ts = it.get("trading_symbol")
                    if ts:
                        match = _symbol_matches(sym_u, ts)
                    else:
                        if inst_key is None:
                            inst_key = str(resolve_instrument_key(sym_u) or "").upper()
                        match = bool(inst_key) and str(it.get("instrument_token", "")).upper() == inst_key
                    oid = str(it.get("order_id") or "")
                    if match and oid and oid not in exclude and oid not in cancelled:
                        if cancel_broker_order("upstox", oid)[0]:
                            cancelled.append(oid)
        elif target_broker == "dhan":
            dhan = cfg.get("dhan", {})
            cid = dhan.get("client_id", "").strip()
            token = dhan.get("access_token", "").strip()
            sec_id = str(resolve_dhan_security_id(sym_u) or "")
            if cid and token:
                req = urllib.request.Request("https://api.dhan.co/v2/orders", headers={
                    "access-token": token, "client-id": cid, "Accept": "application/json", "User-Agent": "Jarvis-Order-Engine"})
                with urllib.request.urlopen(req, timeout=8) as resp:
                    d = json.loads(resp.read().decode())
                for it in (d if isinstance(d, list) else []):
                    st = str(it.get("orderStatus", "")).upper()
                    if st not in ("TRANSIT", "PENDING", "TRIGGER_PENDING"):
                        continue
                    if str(it.get("transactionType", "")).upper() != "SELL":
                        continue
                    if str(it.get("orderType", "")).upper() not in ("STOP_LOSS", "STOP_LOSS_MARKET", "SL", "SL-M"):
                        continue
                    sid_ok = bool(sec_id) and str(it.get("securityId", "")) == sec_id
                    if not (sid_ok or _symbol_matches(sym_u, it.get("tradingSymbol"))):
                        continue
                    oid = str(it.get("orderId") or "")
                    if oid and oid not in exclude and oid not in cancelled:
                        if cancel_broker_order("dhan", oid)[0]:
                            cancelled.append(oid)
        elif target_broker == "zerodha":
            kite = cfg.get("zerodha", {})
            ak = kite.get("api_key", "").strip()
            token = kite.get("access_token", "").strip()
            if ak and token:
                req = urllib.request.Request("https://api.kite.trade/orders", headers={
                    "X-Kite-Version": "3", "Authorization": f"token {ak}:{token}", "User-Agent": "Jarvis-Order-Engine"})
                with urllib.request.urlopen(req, timeout=8) as resp:
                    d = json.loads(resp.read().decode())
                for it in d.get("data", []):
                    if str(it.get("status", "")).upper() not in ("TRIGGER PENDING", "OPEN"):
                        continue
                    if str(it.get("transaction_type", "")).upper() != "SELL" or str(it.get("order_type", "")).upper() not in ("SL", "SL-M"):
                        continue
                    if not _symbol_matches(sym_u, it.get("tradingsymbol")):
                        continue
                    oid = str(it.get("order_id") or "")
                    if oid and oid not in exclude and oid not in cancelled:
                        if cancel_broker_order("zerodha", oid)[0]:
                            cancelled.append(oid)
    except Exception:
        pass

    return cancelled


# ---------------------------------------------------------------------------------------------------------------
# EXIT MEMORY. Brokers keep listing a sold holding (Dhan: totalQty 201 / availableQty 0) until settlement, and the day
# positions that normally net it out reset at the next session. Without a persistent record of "we exited this" the
# position came back as a live ghost: STOP-LOSS BREACHED alerts every 30 min, stops re-placed on shares no longer held,
# and tracked_holdings never pruned (the ghost itself kept it alive). exited_symbols.json is that record.
# ---------------------------------------------------------------------------------------------------------------
EXIT_MARKER_TTL_DAYS = 10
_HOLDINGS_FAILED = set()    # lowercase brokers whose HOLDINGS lookup failed in the latest fetch_all_positions()
_PENDING_SELL_CACHE = {}    # (broker, SYMBOL) -> (epoch, [orders])


def _exit_marker_path():
    return SCRIPT_DIR / "exited_symbols.json"


def load_exit_markers():
    """{SYMBOL: {date, ts, broker, qty, price, source}} with expired entries dropped. Never raises."""
    p = _exit_marker_path()
    try:
        if not p.is_file():
            return {}
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}
        cutoff = time.time() - EXIT_MARKER_TTL_DAYS * 86400
        return {k.upper(): v for k, v in data.items() if isinstance(v, dict) and float(v.get("ts", 0) or 0) >= cutoff}
    except Exception:
        return {}


def mark_symbol_exited(symbol, broker=None, qty=None, price=None, source=""):
    """Record a CONFIRMED exit (sell fill seen, or broker healthy and no longer listing it)."""
    sym = (symbol or "").strip().upper()
    if not sym:
        return
    try:
        data = load_exit_markers()
        data[sym] = {"date": get_ist_now().strftime("%Y-%m-%d"), "ts": time.time(),
                     "broker": str(broker or "").upper(), "qty": int(qty or 0),
                     "price": round(float(price or 0.0), 2), "source": str(source or "")}
        atomic_write_json(_exit_marker_path(), data)
    except Exception as e:
        print(f"Notice writing exit marker for {sym}: {e}")


def clear_exit_marker(symbol):
    """A new buy/fill of the symbol invalidates its exit record."""
    sym = (symbol or "").strip().upper()
    try:
        data = load_exit_markers()
        if sym in data:
            data.pop(sym, None)
            atomic_write_json(_exit_marker_path(), data)
    except Exception:
        pass


def is_exit_marked(symbol, broker=None, entry_date=None, _markers=None):
    """
    True if we recorded an exit for the symbol that is not older than the position being asked about
    (entry_date 'YYYY-MM-DD' later than the exit date means it is a NEW position -> not marked).
    """
    m = (_markers if _markers is not None else load_exit_markers()).get((symbol or "").strip().upper())
    if not m:
        return False
    if broker and m.get("broker") and str(broker).upper() != str(m.get("broker")).upper():
        return False
    ed = str(entry_date or "")[:10]
    if ed and ed > str(m.get("date", "")):
        return False
    return True


def _pending_sell_orders_cached(symbol, broker, ttl=30):
    """list_open_sell_orders with a short cache (the surveillance loop calls this every cycle for ghosts)."""
    key = ((broker or "").lower(), (symbol or "").upper())
    hit = _PENDING_SELL_CACHE.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    try:
        res = list_open_sell_orders(symbol, broker, strict=True)
    except Exception:
        res = None
    # a failed lookup is NOT cached and is reported as None => callers keep the position LIVE (fail-safe)
    if res is not None:
        _PENDING_SELL_CACHE[key] = (time.time(), res)
    return res


def list_open_sell_orders(symbol, broker, strict=False):
    """
    (strict=True re-raises lookup errors instead of returning [] — used where "no orders" and "lookup failed" differ.)
    Open (unfilled) plain LIMIT/MARKET SELL orders for `symbol` — NOT stop orders. This is what a stop-limit becomes
    when it triggers but the price gaps below its limit: the shares are then locked in a pending sell and no stop
    exists any more. Returns [{order_id, broker, quantity, price, order_type, status}] (empty on any lookup failure).
    """
    sym_u = (symbol or "").strip().upper()
    b = (broker or "").strip().lower()
    cfg = load_config()
    out = []
    try:
        if b == "dhan":
            dh = cfg.get("dhan", {})
            cid, tok = dh.get("client_id", "").strip(), dh.get("access_token", "").strip()
            if not (cid and tok):
                return []
            req = urllib.request.Request("https://api.dhan.co/v2/orders", headers={
                "access-token": tok, "client-id": cid, "Accept": "application/json", "User-Agent": "Jarvis-Order-Engine"})
            with urllib.request.urlopen(req, timeout=8) as r:
                d = json.loads(r.read().decode())
            for it in (d if isinstance(d, list) else []):
                if str(it.get("orderStatus", "")).upper() not in ("TRANSIT", "PENDING", "PART_TRADED"):
                    continue
                if str(it.get("transactionType", "")).upper() != "SELL":
                    continue
                if str(it.get("orderType", "")).upper() not in ("LIMIT", "MARKET"):
                    continue
                if not _symbol_matches(sym_u, it.get("tradingSymbol")):
                    continue
                rem = int(it.get("quantity") or 0) - int(it.get("filledQty") or 0)
                out.append({"order_id": str(it.get("orderId")), "broker": "DHAN", "quantity": rem,
                            "price": float(it.get("price") or 0), "order_type": str(it.get("orderType")),
                            "status": str(it.get("orderStatus"))})
        elif b == "upstox":
            tok = cfg.get("upstox", {}).get("access_token", "").strip()
            if not tok:
                return []
            req = urllib.request.Request("https://api.upstox.com/v2/order/retrieve-all", headers={
                "Authorization": f"Bearer {tok}", "Accept": "application/json", "User-Agent": "Jarvis-Order-Engine"})
            with urllib.request.urlopen(req, timeout=8) as r:
                d = json.loads(r.read().decode())
            for it in d.get("data", []):
                if str(it.get("status", "")).lower() not in ("open", "put order req received", "validation pending", "pending"):
                    continue
                if str(it.get("transaction_type", "")).upper() != "SELL":
                    continue
                if str(it.get("order_type", "")).upper() not in ("LIMIT", "MARKET"):
                    continue
                if not _symbol_matches(sym_u, it.get("trading_symbol")):
                    continue
                rem = int(it.get("quantity") or 0) - int(it.get("filled_quantity") or 0)
                out.append({"order_id": str(it.get("order_id")), "broker": "UPSTOX", "quantity": rem,
                            "price": float(it.get("price") or 0), "order_type": str(it.get("order_type")),
                            "status": str(it.get("status"))})
        elif b == "zerodha":
            kt = cfg.get("zerodha", {})
            ak, tok = kt.get("api_key", "").strip(), kt.get("access_token", "").strip()
            if not (ak and tok):
                return []
            req = urllib.request.Request("https://api.kite.trade/orders", headers={
                "X-Kite-Version": "3", "Authorization": f"token {ak}:{tok}", "User-Agent": "Jarvis-Order-Engine"})
            with urllib.request.urlopen(req, timeout=8) as r:
                d = json.loads(r.read().decode())
            for it in d.get("data", []):
                if str(it.get("status", "")).upper() != "OPEN":
                    continue
                if str(it.get("transaction_type", "")).upper() != "SELL":
                    continue
                if str(it.get("order_type", "")).upper() not in ("LIMIT", "MARKET"):
                    continue
                if not _symbol_matches(sym_u, it.get("tradingsymbol")):
                    continue
                out.append({"order_id": str(it.get("order_id")), "broker": "ZERODHA",
                            "quantity": int(it.get("pending_quantity") or it.get("quantity") or 0),
                            "price": float(it.get("price") or 0), "order_type": str(it.get("order_type")),
                            "status": str(it.get("status"))})
    except Exception:
        if strict:
            raise
        return []
    return out


def _finalize_exit(target_pos, order_id, status, exit_qty, abs_qty, prod, trans_type):
    """
    Completes an exit AFTER the broker accepted the market order:
      - confirms the fill; a rejected/cancelled exit leaves the position AND its stop untouched;
      - full fill  -> cancel every stop for the symbol (never the exit order itself);
      - partial exit -> resize the stop to the shares still held (previously ALL stops were cancelled, leaving the
        remainder naked);
      - not yet filled -> keep the stops (protection stays until the sale really happens);
      - logs the EXIT row with the actual price and realized P&L (so the daily kill switch counts manual exits too).
    Returns (ok, result_dict_or_message).
    """
    sym = target_pos["symbol"]
    b = str(target_pos["broker"]).upper()
    oid = str(order_id or "").split()[0]
    entry = float(target_pos.get("avg_price") or 0)
    exit_qty = int(exit_qty)
    abs_qty = int(abs_qty)

    if is_market_open():
        fs = confirm_order_fill(b.lower(), oid, timeout_sec=8.0)
    else:
        fs = {"state": "PENDING", "filled_qty": 0, "avg_price": 0.0, "message": "market closed"}
    state = fs["state"]

    if state == "DEAD":
        return False, (f"Exit order {oid} was NOT filled — broker says {fs.get('message') or 'rejected/cancelled'}. "
                       f"Position and stop-loss left unchanged.")

    if state in ("FILLED", "UNKNOWN"):
        filled = exit_qty            # UNKNOWN: status unreadable -> legacy assumption, flagged in the result
    else:
        filled = min(exit_qty, int(fs.get("filled_qty") or 0))
    avg_px = float(fs.get("avg_price") or 0)
    remaining = abs_qty - filled

    res = {
        "broker": b, "symbol": sym, "order_id": order_id,
        "status": status if state in ("FILLED", "UNKNOWN", "PARTIAL") else "PENDING_FILL",
        "quantity": exit_qty, "filled_qty": filled, "remaining_qty": remaining,
        "product": prod, "trans_type": trans_type, "fill_state": state,
        "exit_price": avg_px, "entry_price": entry,
    }

    if target_pos.get("pending_sells_cancelled"):
        res["pending_sells_cancelled"] = target_pos["pending_sells_cancelled"]

    stop_note = None
    if filled > 0 and trans_type == "SELL":
        try:
            if remaining <= 0:
                cancelled_sl = cancel_symbol_stop_loss(sym, broker=b, exclude_order_ids=[oid])
                if cancelled_sl:
                    res["cancelled_sl_orders"] = cancelled_sl
            else:
                existing = get_pending_gtt_order(sym, broker=b.lower())
                if existing:
                    cancel_duplicate_gtts(existing)
                    changed, msg = ensure_stop_quantity(existing, remaining, product=prod, symbol=sym)
                    stop_note = (f"Stop resized {existing.get('quantity')} -> {remaining} shs" if changed
                                 else ("Stop already covers the remainder" if msg == "already exact" else f"Stop resize failed: {msg}"))
                else:
                    stop_note = f"No active stop found for the remaining {remaining} shs — place one (rearm will do it at 15:20)"
        except Exception as e:
            stop_note = f"Stop clean-up error: {e}"
    elif filled <= 0:
        stop_note = "Exit not filled yet — stop-loss left in place until the sale completes"
    if stop_note:
        res["stop_note"] = stop_note

    if filled > 0:
        pnl = round((avg_px - entry) * filled, 2) if (avg_px > 0 and entry > 0 and trans_type == "SELL") else 0.0
        log_executed_order({
            "timestamp": get_ist_now().strftime("%Y-%m-%d %H:%M:%S IST"),
            "action": "EXIT",
            **{k: res[k] for k in ("broker", "symbol", "order_id", "status", "quantity", "remaining_qty", "product", "trans_type")},
            "quantity": filled,
            "entry_price": entry, "exit_price": round(avg_px, 2) if avg_px else 0.0,
            "pnl": pnl, "fill_state": state,
        })
        update_tracked_holding_on_exit(sym, remaining, exit_price=(avg_px or None), exit_qty=filled, broker=b)
    return True, res


_ORPHAN_SEEN_FILE_NAME = "orphan_stops_seen.json"


def _dhan_sellable_map():
    """
    {SYMBOL: shares actually sellable on Dhan right now} from holdings netted for same-day sells, merged with
    long day-positions. Returns None when either API call fails (callers must then NOT infer anything).
    """
    cfg = load_config()
    dh = cfg.get("dhan", {})
    cid, tok = dh.get("client_id", "").strip(), dh.get("access_token", "").strip()
    if not (cid and tok):
        return None
    hdr = {"access-token": tok, "client-id": cid, "Accept": "application/json", "User-Agent": "Jarvis-Order-Engine"}
    try:
        def _get(u):
            with urllib.request.urlopen(urllib.request.Request(u, headers=hdr), timeout=8) as r:
                return json.loads(r.read().decode())
        positions = _get("https://api.dhan.co/v2/positions")
        holdings = _get("https://api.dhan.co/v2/holdings")
    except Exception:
        return None
    if not isinstance(positions, list) or not isinstance(holdings, list):
        return None
    sells, longs = {}, {}
    for p in positions:
        s = str(p.get("tradingSymbol", "")).strip().upper()
        nq = int(p.get("netQty", 0) or 0)
        if not s:
            continue
        if nq < 0 and str(p.get("productType", "")).upper() in ("CNC", "MTF"):
            sells[s] = sells.get(s, 0) + abs(nq)
        elif nq > 0:
            longs[s] = longs.get(s, 0) + nq
    out = dict(longs)
    for h in holdings:
        s = str(h.get("tradingSymbol", "")).strip().upper()
        if not s:
            continue
        net = int(h.get("totalQty", 0) or 0) - sells.get(s, 0)
        out[s] = max(out.get(s, 0), net)
    return out


def sweep_orphan_stops(min_age_sec=300, dry_run=False):
    """
    Cancels Dhan stop orders (Forever/GTT SELL) that protect shares which are NO LONGER HELD — e.g. the stop that a
    sold stock leaves behind. If one of those fires it would SELL shares we do not own (delivery short + auction
    penalty). Deliberately conservative:
      - Dhan only (the broker whose holdings/position semantics were verified live);
      - the symbol must show ZERO sellable shares (holdings minus same-day sells, and no long position);
      - it must stay an orphan for `min_age_sec` across two sweeps (guards against a transient API glitch);
      - any API failure => do nothing;
      - symbols in config 'ignored_symbols' are never touched.
    Returns a list of dicts describing orphans found/cancelled.
    """
    results = []
    now = time.time()
    seen_f = SCRIPT_DIR / _ORPHAN_SEEN_FILE_NAME
    seen = {}
    try:
        if seen_f.is_file():
            seen = json.loads(seen_f.read_text(encoding="utf-8"))
    except Exception:
        seen = {}
    try:
        stops = list_pending_gtt_orders(None, broker="dhan", strict=True)
    except GttLookupError:
        return results
    sellable = _dhan_sellable_map()
    if sellable is None:
        return results
    ignored = set(s.upper() for s in load_config().get("ignored_symbols", ["MOTHERSON"]))
    still_orphan = set()
    for o in stops:
        sym = (o.get("symbol") or "").upper()
        if not sym or sym in ignored:
            continue
        if sellable.get(sym, 0) > 0:
            continue                      # shares still held -> a legitimate stop
        key = f"DHAN:{o['order_id']}"
        still_orphan.add(key)
        first = float(seen.setdefault(key, now))
        info = {"symbol": sym, "broker": "DHAN", "order_id": o["order_id"], "quantity": o["quantity"],
                "trigger_price": o["trigger_price"], "age_sec": int(now - first), "cancelled": False}
        if (now - first) >= min_age_sec and not dry_run:
            ok, _ = cancel_broker_gtt_order("dhan", o["order_id"])
            info["cancelled"] = bool(ok)
            if ok:
                still_orphan.discard(key)
                try:
                    log_executed_order({
                        "timestamp": get_ist_now().strftime("%Y-%m-%d %H:%M:%S IST"), "symbol": sym, "broker": "DHAN",
                        "action": "CANCEL_ORPHAN_STOP", "status": "CANCELLED", "order_id": o["order_id"],
                        "quantity": o["quantity"], "trigger_price": o["trigger_price"],
                        "notes": "Stop order for shares no longer held (sold) — cancelled automatically"})
                except Exception:
                    pass
        results.append(info)
    seen = {k: v for k, v in seen.items() if k in still_orphan}
    try:
        atomic_write_json(seen_f, seen)
    except Exception:
        pass
    return results


def _journal_open_stop(symbol):
    """Original stop of an OPEN position from Journal.xlsx 'Trade Journal' (server source of truth), else 0.0."""
    sym_u = (symbol or "").strip().upper()
    x_path = SCRIPT_DIR / "Journal.xlsx"
    if not sym_u or not x_path.is_file():
        return 0.0
    try:
        import openpyxl
        wb = openpyxl.load_workbook(x_path, data_only=True, read_only=True)
        try:
            if "Trade Journal" not in wb.sheetnames:
                return 0.0
            found = 0.0
            for r in list(wb["Trade Journal"].iter_rows(values_only=True))[1:]:
                if not r or len(r) < 11:
                    continue
                if str(r[2] or "").strip().upper() != sym_u:
                    continue
                status = str(r[10] or "").upper()
                exit_p = r[8]
                if "CLOSED" not in status and (exit_p is None or exit_p == 0 or exit_p == ""):
                    found = float(r[5] or 0)
            return found
        finally:
            wb.close()
    except Exception:
        return 0.0


def capture_entry_context(symbol, mode_label=None, entry_path="engine_buy"):
    """
    Snapshot of WHY a position was opened, frozen at first fill so trade_log rows can be grouped by setup:
    originating scanner list(s), tier/grade/score, RS, RVOL, IPO setup, and the SA regime at that moment.
    Never raises; a symbol not on candidates_merged.json is tagged in_candidates=False ("off-list" trade).
    """
    sym_u = (symbol or "").strip().upper()
    ctx = {"captured_at": get_ist_now().strftime("%Y-%m-%d %H:%M:%S IST"), "entry_path": entry_path,
           "entry_mode": mode_label or None, "in_candidates": False}
    try:
        with open(SCRIPT_DIR / "candidates_merged.json", "r", encoding="utf-8") as f:
            merged = json.load(f)
        ctx["candidates_as_of"] = merged.get("as_of")
        hit = next((c for c in merged.get("candidates", []) if str(c.get("symbol", "")).upper() == sym_u), None)
        if hit:
            srcs = hit.get("sources") or ([hit["source"]] if hit.get("source") else [])
            ctx.update({
                "in_candidates": True,
                "source": hit.get("source"),
                "sources": sorted(srcs),
                "tier": hit.get("tier") or hit.get("tier_label"),
                "grade": hit.get("grade"),
                "score": hit.get("total_score", hit.get("score")),
                "rs_rating": hit.get("rs_rating"),
                "rvol": hit.get("proj_rvol", hit.get("rvol")),
                "flags": (hit.get("flags") or [])[:6],
                "coil_tag": hit.get("coil_tag"),
                "ipo_setup": hit.get("ipo_setup"),
                "is_sniper": hit.get("is_sniper"),
                "is_blue_sky": hit.get("is_blue_sky"),
                "is_qm_coil": hit.get("is_qm_coil"),
                "atr14": hit.get("atr14"),
            })
    except Exception:
        pass
    try:
        reg = load_market_regime() or {}
        ctx["regime"] = reg.get("state_code") or reg.get("regime_code")
        ctx["swing_allocation_pct"] = reg.get("swing_allocation_pct")
    except Exception:
        pass
    return ctx


def update_tracked_holding_on_fill(symbol, broker, product, quantity, fill_price, sl_price, target_price=None,
                                   entry_context=None):
    """
    Instantly updates tracked_holdings.json and config_credentials.json upon successful order fill.
    Eliminates the double-pyramid race condition and guarantees real-time sync with scanner & cockpit.
    """
    sym_u = (symbol or "").strip().upper()
    b_name = (broker or "").strip().upper()
    prod = "CNC" if b_name == "ZERODHA" else (product.split()[0].upper() if product else "MTF")
    qty = int(quantity)
    f_price = float(fill_price)
    clean_sl = float(sl_price) if sl_price else 0.0
    tgt_p = float(target_price) if target_price else (round(f_price + (abs(f_price - clean_sl) * 2.0), 2) if clean_sl > 0 else round(f_price * 1.05, 2))
    today_str = datetime.now().strftime("%Y-%m-%d")
    clear_exit_marker(sym_u)   # a fresh buy makes any earlier exit record of this symbol stale

    th_file = SCRIPT_DIR / "tracked_holdings.json"
    th_data = {}
    if th_file.is_file():
        try:
            with open(th_file, "r", encoding="utf-8") as f:
                th_data = json.load(f)
        except Exception:
            th_data = {}

    if sym_u in th_data:
        # Pyramiding fill: blend weighted average entry price
        old_qty = int(th_data[sym_u].get("qty", 0))
        old_entry = float(th_data[sym_u].get("entry_price", f_price) or f_price)
        total_qty = old_qty + qty
        new_avg = round(((old_qty * old_entry) + (qty * f_price)) / total_qty, 2) if total_qty > 0 else f_price
        old_sl = float(th_data[sym_u].get("sl", 0) or 0)
        new_sl = max(clean_sl, old_sl) if clean_sl > 0 else old_sl

        # R PER LOT: every lot keeps its own entry + original stop. Build the first lot from the best
        # available ORIGINAL stop (locked value > Journal.xlsx > stored initial > current stop > this add's stop).
        lots = th_data[sym_u].get("lots")
        if not lots:
            first_ini = 0.0
            if th_data[sym_u].get("initial_sl_locked"):
                first_ini = float(th_data[sym_u].get("initial_sl") or 0)
            if first_ini <= 0:
                first_ini = _journal_open_stop(sym_u)
            if first_ini <= 0:
                first_ini = float(th_data[sym_u].get("initial_sl") or th_data[sym_u].get("sl") or 0) or clean_sl
            lots = [{"qty": old_qty, "entry_price": round(old_entry, 2), "initial_sl": round(first_ini, 2),
                     "ts": th_data[sym_u].get("entry_ts")}]
        lots.append({"qty": qty, "entry_price": round(f_price, 2), "initial_sl": round(clean_sl, 2), "ts": time.time()})

        th_data[sym_u].update({
            "broker": b_name,
            "product": prod,
            "qty": total_qty,
            "entry_price": new_avg,
            "sl": new_sl,
            "target": tgt_p,
            "lots": lots,
            "initial_sl": lots[0]["initial_sl"],
            "initial_sl_locked": True,
            "notes": f"{b_name} Holding | Pyramided (+{qty} shs @ ₹{f_price:,.2f})"
        })
    else:
        # Fresh initial position
        th_data[sym_u] = {
            "broker": b_name,
            "product": prod,
            "qty": qty,
            "entry_price": round(f_price, 2),
            "sl": clean_sl,
            # ORIGINAL 1R stop, locked once at first fill — ratchets/rearm only ever move "sl" (current stop)
            "initial_sl": clean_sl,
            "initial_sl_locked": bool(clean_sl > 0),
            "lots": [{"qty": qty, "entry_price": round(f_price, 2), "initial_sl": round(clean_sl, 2), "ts": time.time()}],
            "target": round(tgt_p, 2),
            "entry_date": today_str,
            "entry_ts": time.time(),
            "entry_time_ist": get_ist_now().strftime("%Y-%m-%d %H:%M:%S IST"),
            "highest_ltp": float(f_price),
            "highest_r": 0.0,
            "notes": f"{b_name} {prod} Position (Live Executed)",
            # frozen setup snapshot -> trade_log setup_* fields -> setup_expectancy.py
            "entry_context": entry_context or capture_entry_context(sym_u),
        }
        _atr = (th_data[sym_u]["entry_context"] or {}).get("atr14")
        if _atr and float(_atr) > 0:
            th_data[sym_u]["entry_atr"] = round(float(_atr), 2)

    try:
        atomic_write_json(th_file, th_data)
    except Exception as e:
        print(f"Error persisting tracked_holdings.json on fill: {e}")


def update_tracked_holding_on_exit(symbol, remaining_qty, exit_price=None, exit_reason="🚨 MANUAL EXIT", broker=None, notes=None, exit_qty=None):
    """Updates or prunes symbol from tracked_holdings.json upon partial or full exit and records post-mortem."""
    sym_u = (symbol or "").strip().upper()
    th_file = SCRIPT_DIR / "tracked_holdings.json"
    if th_file.is_file():
        try:
            with open(th_file, "r", encoding="utf-8") as f:
                th_data = json.load(f)
            if sym_u in th_data:
                meta_saved = dict(th_data[sym_u])
                if remaining_qty <= 0:
                    del th_data[sym_u]
                    mark_symbol_exited(sym_u, broker or meta_saved.get("broker"), exit_qty or meta_saved.get("qty"),
                                       exit_price or 0.0, "manual_or_engine_exit")
                    # Centralized Post-Mortem Logging on Exit
                    try:
                        from trade_post_mortem import record_trade_post_mortem
                        ex_p = float(exit_price or meta_saved.get("sl") or meta_saved.get("recommended_sl") or meta_saved.get("entry_price") or 0.0)
                        record_trade_post_mortem(
                            symbol=sym_u,
                            exit_price=ex_p,
                            exit_qty=int(exit_qty or meta_saved.get("qty", 1)),
                            exit_reason=exit_reason,
                            broker=broker or meta_saved.get("broker"),
                            notes=notes or "Position exited via execution engine",
                            meta=meta_saved,
                            exit_source=("broker_fill" if exit_price else "estimated_from_stop")
                        )
                    except Exception as ex_pm:
                        print(f"Notice logging post-mortem in update_tracked_holding_on_exit: {ex_pm}")
                else:
                    th_data[sym_u]["qty"] = int(remaining_qty)
                    th_data[sym_u]["notes"] = str(th_data[sym_u].get("notes", "")) + f" | Partial Exit ({remaining_qty} shs remaining)"
                atomic_write_json(th_file, th_data)
        except Exception as e:
            print(f"Notice updating tracked_holdings on exit: {e}")


# ---------------------------------------------------------
# P7: Daily Drawdown Circuit Breaker ("Account Kill Switch")
# ---------------------------------------------------------
KILL_SWITCH_FILE = SCRIPT_DIR / "kill_switch.json"
MAX_DAILY_LOSS_DEFAULT = 4000.0  # ₹4,000 max daily loss limit (~2.5R to 4R)


def _snapshot_carried_positions():
    """'SYMBOL' keys of positions held going into the day (tracked_holdings.json at the daily reset).
    The kill switch polices same-day overtrading only: exits of these carried positions never count."""
    th_file = SCRIPT_DIR / "tracked_holdings.json"
    try:
        with open(th_file, "r", encoding="utf-8") as f:
            th = json.load(f)
        return sorted(str(k).strip().upper() for k, v in th.items() if int((v or {}).get("qty", 0) or 0) != 0)
    except Exception:
        return []


def load_kill_switch_state():
    """Loads daily kill switch state. Automatically resets for fresh trading day.
    The reset (first check after midnight — the bot's surveillance loop runs continuously) snapshots the positions
    carried overnight; see get_daily_realized_pnl."""
    now = get_ist_now()
    today_str = now.strftime("%Y-%m-%d")
    default_state = {
        "date": today_str,
        "is_tripped": False,
        "daily_realized_pnl": 0.0,
        "max_daily_loss_limit": MAX_DAILY_LOSS_DEFAULT,
        "tripped_at": None,
        "reason": None,
        "carried_positions": _snapshot_carried_positions(),
        "carried_snapshot_at": now.strftime("%Y-%m-%d %H:%M:%S IST"),
    }
    if KILL_SWITCH_FILE.is_file():
        try:
            with open(KILL_SWITCH_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("date") == today_str:
                if "carried_positions" not in data:   # state written today by the old code: take the snapshot now
                    data["carried_positions"] = default_state["carried_positions"]
                    data["carried_snapshot_at"] = default_state["carried_snapshot_at"] + " (late)"
                    save_kill_switch_state(data)
                return data
            # New trading day: save auto-reset state
            save_kill_switch_state(default_state)
            return default_state
        except Exception:
            pass
    return default_state


def save_kill_switch_state(state):
    """Persists kill switch state to disk safely."""
    try:
        with open(KILL_SWITCH_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
        return True
    except Exception as e:
        print(f"Error saving kill switch state: {e}")
        return False


def get_daily_realized_pnl(carried=None, breakdown=None):
    """
    Realized P&L of TODAY'S trades only (kill switch = same-day overtrading discipline).
    An exit today counts when the symbol was bought today: either a BUY was placed today (orders_log), or the
    symbol was not among the positions carried into the day (`carried`, the daily-reset snapshot; manual broker-app
    entries are covered this way). Exits of positions carried from previous days are ignored.
    `breakdown` (optional list) receives {"symbol", "pnl", "counted"} per exit for reporting.
    """
    today_str = get_ist_now().strftime("%Y-%m-%d")
    if carried is None:
        carried = load_kill_switch_state().get("carried_positions") or []
    carried = {str(s).strip().upper() for s in carried}
    log_f = SCRIPT_DIR / "orders_log.json"
    realized_pnl = 0.0
    if not log_f.is_file():
        return 0.0
    try:
        with open(log_f, "r", encoding="utf-8") as f:
            logs = json.load(f)
        first_buy_today = {}   # symbol -> earliest BUY timestamp today (exits of a carried lot BEFORE it stay ignored)
        for e in logs:
            e_ts = str(e.get("timestamp", ""))
            if e_ts.startswith(today_str) and e.get("action") == "BUY" and str(e.get("status", "")).upper() == "PLACED":
                s = str(e.get("symbol", "")).strip().upper()
                first_buy_today[s] = min(first_buy_today.get(s, e_ts), e_ts)
        for entry in logs:
            ts = entry.get("timestamp", "")
            if ts.startswith(today_str) and entry.get("action") in ("EXIT", "SELL"):
                sym = str(entry.get("symbol", "")).strip().upper()
                pnl_val = float(entry.get("pnl") or entry.get("realized_pnl") or 0.0)
                counted = (sym not in carried) or (sym in first_buy_today and str(ts) >= first_buy_today[sym])
                if counted:
                    realized_pnl += pnl_val
                if breakdown is not None:
                    breakdown.append({"symbol": sym, "pnl": round(pnl_val, 2), "counted": counted})
    except Exception:
        pass
    return round(realized_pnl, 2)


def check_daily_kill_switch():
    """
    Evaluates whether the daily drawdown limit has been breached.
    Returns (is_tripped: bool, reason: str or None).
    """
    state = load_kill_switch_state()
    if state.get("is_tripped", False):
        return True, state.get("reason", "Daily Drawdown Kill Switch is ACTIVE")

    bd = []
    realized = get_daily_realized_pnl(carried=state.get("carried_positions") or [], breakdown=bd)
    state["daily_realized_pnl"] = realized
    state["ignored_carried_exits"] = [f"{b['symbol']} {b['pnl']:+,.0f}" for b in bd if not b["counted"]]
    limit = float(state.get("max_daily_loss_limit", MAX_DAILY_LOSS_DEFAULT))

    if realized <= -abs(limit):
        state["is_tripped"] = True
        state["tripped_at"] = get_ist_now().strftime("%Y-%m-%d %H:%M:%S IST")
        trades = ", ".join(f"{b['symbol']} {b['pnl']:+,.0f}" for b in bd if b["counted"])
        state["reason"] = (f"Daily Loss Limit Breached: today's trades realized -₹{abs(realized):,.0f} "
                           f"(Limit: -₹{limit:,.0f}) [{trades}]")
        save_kill_switch_state(state)
        return True, state["reason"]

    save_kill_switch_state(state)
    return False, None


def reset_daily_kill_switch(manual=True):
    """Manually resets the kill switch if authorized by user."""
    state = load_kill_switch_state()
    state["is_tripped"] = False
    state["tripped_at"] = None
    state["reason"] = "Manually reset by user" if manual else None
    save_kill_switch_state(state)
    return True, "Kill switch has been reset. Trading enabled."


# ---------------------------------------------------------
# P4: Portfolio Heat Sieve & Exposure Capacity Guard
# ---------------------------------------------------------
MAX_PORTFOLIO_VAR_INR = 10000.0  # ₹10,000 max open Value at Risk (~2.0% on ₹5L capital)


def check_portfolio_risk_capacity(symbol=None, additional_risk_inr=1000):
    """
    Evaluates total open Value-at-Risk, total portfolio slots (max 10),
    active risk slots under fire against SA regime limits (Expansion: 5, Chop: 3, Washout: 1),
    and daily entry pacing.
    Returns (allowed: bool, details: dict or str).
    """
    try:
        cfg = load_config()
        swing_cfg = cfg.get("risk_parameters", {}).get("swing", {})
        max_total_slots = int(swing_cfg.get("total_portfolio_slots") or swing_cfg.get("max_open_positions") or 10)
        sa_limits = swing_cfg.get("sa_active_risk_slots", {
            "EXPANSION": 5, "IGNITION": 5, "SELECTIVE": 4, "CHOP": 3, "WASHOUT": 0, "CLIMAX": 0, "DEFENSIVE": 0, "NORMAL": 5, "NEUTRAL": 3
        })
        daily_limits = swing_cfg.get("daily_new_entry_limits", {
            "EXPANSION": 3, "IGNITION": 3, "SELECTIVE": 2, "CHOP": 1, "WASHOUT": 0, "CLIMAX": 0, "DEFENSIVE": 0, "NORMAL": 2, "NEUTRAL": 1
        })
        max_var = float(swing_cfg.get("max_portfolio_var_inr", MAX_PORTFOLIO_VAR_INR))

        live_pos, _, _ = fetch_all_positions()
        active_positions = [p for p in live_pos if int(p.get("qty", 0) or 0) > 0]
        total_open_count = len(active_positions)

        sym_clean = (symbol or "").strip().upper()
        is_existing = any(p["symbol"].upper() == sym_clean for p in active_positions)

        # Fetch metadata and tracked holdings to classify positions
        logged = get_open_trades_from_logs()
        th_file = SCRIPT_DIR / "tracked_holdings.json"
        th_data = {}
        if th_file.is_file():
            try:
                with open(th_file, "r", encoding="utf-8") as f:
                    th_data = json.load(f)
            except Exception:
                pass

        total_var = 0.0
        for p in active_positions:
            p_sym = p["symbol"].upper()
            p_qty = int(p.get("qty", 0) or 0)
            meta = logged.get(p_sym, {})
            th_meta = th_data.get(p_sym, {})

            p_entry = float(th_meta.get("entry_price") or meta.get("entry_price") or p.get("avg_price", 0) or 0)
            sl_candidates = [
                float(meta.get("stop_loss", 0) or 0),
                float(th_meta.get("sl", 0) or 0),
                float(th_meta.get("recommended_sl", 0) or 0)
            ]
            p_sl = max(sl_candidates) if sl_candidates else 0.0

            if p_sl > 0 and p_entry > p_sl:
                total_var += (p_entry - p_sl) * p_qty
            elif p_entry > 0 and p_sl <= 0:
                total_var += (p_entry * 0.02) * p_qty  # 2% fallback

            total_var = round(total_var, 2)

        # Determine SA market regime
        regime = load_market_regime()
        regime_code = str(regime.get("state_code") or regime.get("regime_code", "NORMAL")).upper()
        alloc_pct = regime.get("swing_allocation_pct", 100)
        is_defensive = regime_code in ("DEFENSIVE", "DEFENSIVE_WATERFALL", "CLIMAX", "WASHOUT") or alloc_pct == 0

        # Resolve SA active risk slot limit
        default_sa_slots = 0 if is_defensive else 5
        if "EXPANSION" in regime_code or "IGNITION" in regime_code or "NORMAL" in regime_code:
            default_sa_slots = 5
        elif "NEUTRAL" in regime_code or "CHOP" in regime_code or "SELECTIVE" in regime_code:
            default_sa_slots = 3
        elif "WASHOUT" in regime_code or "CLIMAX" in regime_code or "DEFENSIVE" in regime_code:
            default_sa_slots = 0

        max_slots = int(sa_limits.get(regime_code, default_sa_slots))

        # Check daily entries today
        today_str = get_ist_now().strftime("%Y-%m-%d")
        distinct_entries_today = set()
        if ORDERS_LOG_FILE.is_file():
            try:
                with open(ORDERS_LOG_FILE, "r", encoding="utf-8") as f:
                    olog = json.load(f)
                for o in olog:
                    odate = str(o.get("date") or o.get("timestamp") or "")[:10]
                    # FAILED / REJECTED / CANCELLED attempts never produced a position — they must not eat the daily quota
                    if str(o.get("status", "")).upper() in ("FAILED", "REJECTED", "CANCELLED", "ERROR"):
                        continue
                    if odate == today_str and str(o.get("action", "")).upper() in ("BUY", "ENTRY"):
                        osym = str(o.get("symbol", "")).upper()
                        if osym:
                            distinct_entries_today.add(osym)
            except Exception:
                pass

        entries_today_count = len(distinct_entries_today)
        default_daily_limit = 0 if is_defensive else 2
        if "EXPANSION" in regime_code:
            default_daily_limit = 3
        elif "NORMAL" in regime_code:
            default_daily_limit = 2
        elif "NEUTRAL" in regime_code or "CHOP" in regime_code:
            default_daily_limit = 1
        elif "WASHOUT" in regime_code or "CLIMAX" in regime_code or "DEFENSIVE" in regime_code:
            default_daily_limit = 0

        max_daily_entries = int(daily_limits.get(regime_code, default_daily_limit))
        proj_var = total_var + float(additional_risk_inr or 0)

        # Evaluation of constraints
        blocked_reason = None

        # Check 1: Total Portfolio Capacity (Hard Ceiling: 10 Holdings)
        if not is_existing and total_open_count >= max_total_slots:
            blocked_reason = f"Portfolio total capacity saturated ({total_open_count}/{max_total_slots} open positions across brokers). Exit an open position before adding new exposure."
        
        # Check 2: SA Regime Active Capacity (Expansion: 5, Chop: 3, Washout: 1)
        elif not is_existing and total_open_count >= max_slots:
            blocked_reason = f"SA Regime Capacity Saturated: {total_open_count}/{max_slots} active positions in {regime_code} regime. Preserving capital against regime headwinds."

        # Check 3: Daily Entry Throttle (Pacing Guard against morning cluster risk)
        elif not is_existing and max_daily_entries == 0:
            blocked_reason = f"New entries locked in {regime_code} regime (Cash preservation mandate)."
        elif not is_existing and entries_today_count >= max_daily_entries:
            blocked_reason = f"Daily entry limit reached: {entries_today_count}/{max_daily_entries} new trades initiated today in {regime_code} regime (Pacing guard). Preserving capital against cluster risk."

        # Check 4: Total Open Value-at-Risk (VaR) Cap
        elif proj_var > max_var:
            blocked_reason = f"Portfolio Heat Saturated: Total Open VaR is ₹{total_var:,.0f} (+₹{additional_risk_inr:,.0f} would exceed ₹{max_var:,.0f} max limit)."

        # If evaluating for an actual order execution (symbol is provided), block with error message
        if symbol is not None and blocked_reason:
            return False, blocked_reason

        payload = {
            "allowed": (blocked_reason is None),
            "blocked_reason": blocked_reason,
            "open_count": total_open_count,
            "max_slots": max_slots,
            "max_total_slots": max_total_slots,
            "entries_today_count": entries_today_count,
            "max_daily_entries": max_daily_entries,
            "total_var": total_var,
            "proj_var": proj_var,
            "max_var": max_var,
            "headroom_var": max(0.0, max_var - total_var),
            "regime_code": regime_code,
            "is_defensive": is_defensive
        }

        return (blocked_reason is None), payload
    except Exception as e:
        return True, {"note": f"Capacity check bypassed on error: {e}"}


def _fetch_order_fill_status(broker, order_id):
    """
    One read-only status query. Returns dict {state, filled_qty, avg_price, message} where state is one of
    FILLED | PARTIAL | PENDING | DEAD | UNKNOWN (UNKNOWN = the status API could not be read).
    """
    b = (broker or "").lower()
    cfg = load_config()
    oid = str(order_id or "").split()[0] if order_id else ""
    if not oid or oid == "N/A":
        return {"state": "UNKNOWN", "filled_qty": 0, "avg_price": 0.0, "message": "no order id"}
    try:
        if b == "upstox":
            tok = cfg.get("upstox", {}).get("access_token", "").strip()
            req = urllib.request.Request(
                f"https://api.upstox.com/v2/order/details?order_id={urllib.parse.quote(oid)}",
                headers={"Authorization": f"Bearer {tok}", "Accept": "application/json", "User-Agent": "Jarvis-Order-Engine"})
            with urllib.request.urlopen(req, timeout=6) as r:
                d = json.loads(r.read().decode()).get("data") or {}
            if isinstance(d, list):
                d = d[-1] if d else {}
            st = str(d.get("status", "")).lower()
            if not st:
                return {"state": "UNKNOWN", "filled_qty": 0, "avg_price": 0.0, "message": "order not found / empty status"}
            filled = int(d.get("filled_quantity") or 0)
            qty = int(d.get("quantity") or 0)
            avg = float(d.get("average_price") or 0)
            msg = d.get("status_message") or d.get("status_message_raw") or st
            if st == "complete" or (qty and filled >= qty):
                return {"state": "FILLED", "filled_qty": filled or qty, "avg_price": avg, "message": msg}
            if st in ("rejected", "cancelled", "canceled"):
                return {"state": "DEAD" if filled <= 0 else "PARTIAL", "filled_qty": filled, "avg_price": avg, "message": msg}
            return {"state": "PARTIAL" if filled > 0 else "PENDING", "filled_qty": filled, "avg_price": avg, "message": msg}
        if b == "dhan":
            dh = cfg.get("dhan", {})
            req = urllib.request.Request(
                f"https://api.dhan.co/v2/orders/{urllib.parse.quote(oid)}",
                headers={"access-token": dh.get("access_token", "").strip(), "client-id": dh.get("client_id", "").strip(),
                         "Accept": "application/json", "User-Agent": "Jarvis-Order-Engine"})
            with urllib.request.urlopen(req, timeout=6) as r:
                d = json.loads(r.read().decode())
            if isinstance(d, list):
                d = d[0] if d else {}
            st = str(d.get("orderStatus", "")).upper()
            if not st:
                return {"state": "UNKNOWN", "filled_qty": 0, "avg_price": 0.0, "message": "order not found / empty status"}
            filled = int(d.get("filledQty") or 0)
            qty = int(d.get("quantity") or 0)
            avg = float(d.get("averageTradedPrice") or 0)
            msg = d.get("omsErrorDescription") or st
            if st == "TRADED" or (qty and filled >= qty):
                return {"state": "FILLED", "filled_qty": filled or qty, "avg_price": avg, "message": msg}
            if st in ("REJECTED", "CANCELLED", "EXPIRED"):
                return {"state": "DEAD" if filled <= 0 else "PARTIAL", "filled_qty": filled, "avg_price": avg, "message": msg}
            return {"state": "PARTIAL" if filled > 0 else "PENDING", "filled_qty": filled, "avg_price": avg, "message": msg}
        if b == "zerodha":
            kt = cfg.get("zerodha", {})
            req = urllib.request.Request(
                f"https://api.kite.trade/orders/{urllib.parse.quote(oid)}",
                headers={"X-Kite-Version": "3", "Authorization": f"token {kt.get('api_key','').strip()}:{kt.get('access_token','').strip()}",
                         "User-Agent": "Jarvis-Order-Engine"})
            with urllib.request.urlopen(req, timeout=6) as r:
                hist = json.loads(r.read().decode()).get("data") or []
            d = hist[-1] if hist else {}
            st = str(d.get("status", "")).upper()
            if not st:
                return {"state": "UNKNOWN", "filled_qty": 0, "avg_price": 0.0, "message": "order not found / empty status"}
            filled = int(d.get("filled_quantity") or 0)
            qty = int(d.get("quantity") or 0)
            avg = float(d.get("average_price") or 0)
            msg = d.get("status_message") or st
            if st == "COMPLETE" or (qty and filled >= qty):
                return {"state": "FILLED", "filled_qty": filled or qty, "avg_price": avg, "message": msg}
            if st in ("REJECTED", "CANCELLED"):
                return {"state": "DEAD" if filled <= 0 else "PARTIAL", "filled_qty": filled, "avg_price": avg, "message": msg}
            return {"state": "PARTIAL" if filled > 0 else "PENDING", "filled_qty": filled, "avg_price": avg, "message": msg}
    except Exception as e:
        return {"state": "UNKNOWN", "filled_qty": 0, "avg_price": 0.0, "message": f"status query failed: {e}"}
    return {"state": "UNKNOWN", "filled_qty": 0, "avg_price": 0.0, "message": f"unsupported broker {b}"}


def confirm_order_fill(broker, order_id, timeout_sec=8.0, poll_sec=1.0):
    """Polls the broker until the order is FILLED or DEAD (rejected/cancelled) or the timeout lapses."""
    deadline = time.time() + timeout_sec
    last = {"state": "UNKNOWN", "filled_qty": 0, "avg_price": 0.0, "message": ""}
    while True:
        last = _fetch_order_fill_status(broker, order_id)
        if last["state"] in ("FILLED", "DEAD"):
            return last
        if time.time() >= deadline:
            return last
        time.sleep(poll_sec)


_ORDER_GUARD_LOCK = threading.Lock()
_ORDER_IN_FLIGHT = set()      # (symbol, broker) currently being processed
_ORDER_LAST_SUBMIT = {}       # (symbol, broker) -> epoch of last order that reached the broker
ORDER_DUPLICATE_WINDOW_SEC = 90


def get_failed_hard_gates(calc):
    """Names of the strategy hard gates this order fails ([] = all pass). Fail-closed: a missing checklist is a failure."""
    ck = (calc or {}).get("checklist") or {}
    if ck.get("hard_gates_passed"):
        return []
    return list(ck.get("failed_hard_gates") or []) or ["Checklist unavailable"]


def execute_broker_order(symbol, mode_arg="mod", sl_mode="lod", broker=None, force=False):
    """
    Duplicate-order guard around the real pipeline: blocks a second BUY for the same symbol+broker while the first
    is still in flight (double-tapped Telegram button, retried callback) and for ORDER_DUPLICATE_WINDOW_SEC after a
    successful submission. A deliberate pyramid add is still possible after the window.
    force=True: deliberate override of failed strategy hard gates (logged as hard_gate_override in the order log).
    """
    try:
        sym_key = resolve_symbol(symbol)
    except Exception:
        sym_key = (symbol or "").strip().upper()
    b_key = (broker or get_default_broker() or "").strip().lower()
    key = (sym_key, b_key)
    with _ORDER_GUARD_LOCK:
        if key in _ORDER_IN_FLIGHT:
            return False, f"⏳ Order for {sym_key} on {b_key.upper()} is already being processed — duplicate ignored."
        last = _ORDER_LAST_SUBMIT.get(key, 0)
        if time.time() - last < ORDER_DUPLICATE_WINDOW_SEC:
            return False, (f"⏳ A {sym_key} order on {b_key.upper()} was just submitted {int(time.time() - last)}s ago — "
                           f"duplicate blocked. Wait {ORDER_DUPLICATE_WINDOW_SEC}s for a deliberate add-on.")
        _ORDER_IN_FLIGHT.add(key)
    try:
        ok, res = _execute_broker_order_impl(symbol, mode_arg=mode_arg, sl_mode=sl_mode, broker=broker, force=force)
        if ok:
            with _ORDER_GUARD_LOCK:
                _ORDER_LAST_SUBMIT[key] = time.time()
        return ok, res
    finally:
        with _ORDER_GUARD_LOCK:
            _ORDER_IN_FLIGHT.discard(key)


def _execute_broker_order_impl(symbol, mode_arg="mod", sl_mode="lod", broker=None, force=False):
    """
    Executes full pipeline across any requested broker:
    Upstox (MTF), Dhan (MTF), or Zerodha (CNC).
    Uses Marketable Limit Order (+0.3% max ceiling) to eliminate slippage on volatile breakouts.
    Guarded by P7 Kill Switch and P4 Portfolio Heat Sieve.
    """
    symbol = resolve_symbol(symbol)
    target_broker = (broker or get_default_broker()).strip().lower()
    if target_broker not in SUPPORTED_BROKERS:
        target_broker = "upstox"

    # P7: Daily Drawdown Kill Switch Pre-Flight Check
    is_killed, kill_reason = check_daily_kill_switch()
    if is_killed:
        return False, f"🚨 ORDER BLOCKED: {kill_reason}"

    quote_data, err = fetch_live_quote(symbol)
    if not quote_data:
        return False, err

    calc = calculate_order_sizing(quote_data, mode_arg=mode_arg, sl_mode=sl_mode)
    if calc["quantity"] <= 0:
        if "DEFENSIVE BLOCKED" in str(calc.get("mode_label", "")):
            return False, f"🛡️ ORDER BLOCKED: {calc.get('regime_note') or 'Defensive regime (0% allocation)'}"
        return False, f"Calculated quantity is 0. LTP (₹{calc['ltp']}) exceeds allocated size (₹{calc['target_size']:,})."

    # Strategy hard gates (same gates the shadow engine enforces). Blocked unless deliberately forced.
    failed_gates = get_failed_hard_gates(calc)
    if failed_gates and not force:
        return False, ("⛔ ORDER BLOCKED — hard gate failed: " + ", ".join(failed_gates)
                       + f". Re-send /buy {symbol} ... force to override deliberately.")
    calc["failed_hard_gates"] = failed_gates
    calc["hard_gate_override"] = bool(failed_gates)

    # P4: Portfolio Heat Sieve Pre-Flight Check
    additional_risk = calc.get("total_risk_inr", 1000)
    heat_ok, heat_info = check_portfolio_risk_capacity(symbol=symbol, additional_risk_inr=additional_risk)
    if not heat_ok:
        return False, f"🛡️ ORDER BLOCKED: {heat_info}"

    # PYRAMID SAFETY: the broker stop must cover the TOTAL position (shares already held + this add), not just the
    # add-on. Read the existing quantity BEFORE the order goes out (an instant fill would otherwise be double counted).
    pre_order_qty = 0
    try:
        for lp in (fetch_all_positions()[0] or []):
            if str(lp.get("symbol", "")).upper() == symbol.upper() and str(lp.get("broker", "")).lower() == target_broker:
                pre_order_qty = max(pre_order_qty, int(lp.get("qty", 0) or 0))
        if pre_order_qty <= 0:
            _hi = get_active_holding_info(symbol)
            if _hi and str(_hi.get("broker", "")).lower() == target_broker:
                pre_order_qty = int(_hi.get("qty", 0) or 0)
    except Exception as _pq_err:
        print(f"Notice reading pre-order quantity for {symbol}: {_pq_err}")
    pre_order_qty = max(0, pre_order_qty)
    protect_qty = pre_order_qty + int(calc["quantity"])

    product_label = "MTF"
    ltp = float(calc.get("ltp", 0) or 0)
    # Marketable Limit Order (+0.3% slippage protection ceiling with min ₹1 buffer): clean integer price without fractional decimals
    marketable_limit = max(round_to_clean_int(ltp) + 1, round_to_clean_int(ltp * 1.003)) if ltp > 0 else 0
    order_type = "LIMIT" if marketable_limit > 0 else "MARKET"
    order_price = int(marketable_limit) if marketable_limit > 0 else 0

    # Execute at designated broker
    if target_broker == "upstox":
        success, resp = place_upstox_mtf_order(
            instrument_key=calc["instrument_key"],
            quantity=calc["quantity"],
            order_type=order_type,
            price=order_price
        )
    elif target_broker == "dhan":
        success, resp = place_dhan_mtf_order(
            symbol=symbol,
            quantity=calc["quantity"],
            order_type=order_type,
            price=order_price
        )
    elif target_broker == "zerodha":
        product_label = "CNC (Delivery)"
        success, resp = place_zerodha_order(
            symbol=symbol,
            quantity=calc["quantity"],
            order_type=order_type,
            product="CNC",
            price=order_price
        )
    else:
        return False, f"Unsupported broker: {target_broker}"

    now_ist = get_ist_now().strftime("%Y-%m-%d %H:%M:%S IST")

    # FILL CONFIRMATION: "accepted by the broker" is not "bought". Only shares actually filled get a stop and are
    # tracked. Outside market hours (AMO) nothing can fill yet, so the position is not recorded until it does.
    fill_state = "N/A"
    filled_qty = 0
    fill_price = float(calc.get("ltp") or 0)
    fill_msg = ""
    if success:
        if not is_market_open():
            fill_state, fill_msg = "PENDING", "after-market order queued; fills at next open"
        else:
            fs = confirm_order_fill(target_broker, resp)
            # UNFILLED AFTER THE CONFIRMATION WINDOW: the entry is a limit capped at LTP+0.3%. If price ran away from the
            # cap the order just sits there and can fill minutes/hours later, after the setup is gone, with no stop and
            # no tracking. Default: cancel what is still unfilled (keep any partial fill). Set
            # config "entry_unfilled_action": "keep" to leave it working (legacy).
            if fs["state"] in ("PENDING", "PARTIAL") and str(load_config().get("entry_unfilled_action", "cancel")).lower() != "keep":
                oid_c = str(resp).split()[0]
                c_ok, c_msg = cancel_broker_order(target_broker, oid_c)
                time.sleep(1.0)
                fs2 = _fetch_order_fill_status(target_broker, oid_c)
                if fs2["state"] != "UNKNOWN":
                    fs = fs2
                    fs["message"] = (fs.get("message") or "") + (" | unfilled remainder cancelled" if c_ok else " | cancel attempt failed")
                else:
                    fs["message"] = (fs.get("message") or "") + (" | cancel sent, status unreadable" if c_ok else " | cancel attempt failed")
            fill_state, fill_msg = fs["state"], fs.get("message", "")
            if fs["state"] == "FILLED":
                filled_qty = int(fs["filled_qty"] or calc["quantity"])
            elif fs["state"] == "PARTIAL":
                filled_qty = int(fs["filled_qty"] or 0)
            elif fs["state"] == "UNKNOWN":
                filled_qty = int(calc["quantity"])  # status API unreadable: legacy behaviour (assume filled), flagged
            if fs.get("avg_price"):
                fill_price = float(fs["avg_price"])
            if fs["state"] == "DEAD":
                success = False
                resp = f"Order not filled — broker says {fill_msg or 'rejected/cancelled'} (order {str(resp).split()[0]})"
                if "remainder cancelled" in fill_msg:
                    resp = (f"Entry NOT filled within the confirmation window (price moved beyond the +0.3% limit) — "
                            f"order {str(resp).split()[-1].rstrip(')')} cancelled, no position opened.")
    protect_qty = pre_order_qty + filled_qty

    # Hard Broker Stop-Loss Placement (Permanent Cloud GTT with Day Order Fallback)
    sl_placed = False
    sl_order_id = None
    sl_error = None
    if success and filled_qty > 0 and calc.get("stop_loss") and float(calc["stop_loss"]) > 0:
        cfg = load_config()
        if cfg.get("auto_place_broker_sl", True):
            # 1. Primary: Submit 1-Year Permanent Cloud GTT directly to broker orderbook
            sl_ok, sl_res = place_broker_gtt_stop_loss(
                broker=target_broker,
                symbol=symbol,
                quantity=protect_qty,
                sl_price=calc["stop_loss"],
                instrument_key=calc.get("instrument_key"),
                product=product_label.split()[0]
            )
            if sl_ok:
                sl_placed = True
                sl_order_id = sl_res
            else:
                # 2. Fallback: Submit regular day Stop-Loss order if GTT rejected
                sl_day_ok, sl_day_res = place_broker_stop_loss(
                    broker=target_broker,
                    symbol=symbol,
                    quantity=protect_qty,
                    sl_price=calc["stop_loss"],
                    instrument_key=calc.get("instrument_key"),
                    product=product_label.split()[0]
                )
                sl_placed = sl_day_ok
                if sl_day_ok:
                    sl_order_id = sl_day_res
                else:
                    sl_error = f"GTT: {sl_res} | DaySL: {sl_day_res}"

    calc["sl_placed"] = sl_placed
    calc["sl_order_id"] = sl_order_id
    calc["sl_error"] = sl_error
    calc["sl_protected_qty"] = protect_qty if filled_qty > 0 else pre_order_qty
    calc["pre_order_qty"] = pre_order_qty
    calc["fill_state"] = fill_state
    calc["filled_qty"] = filled_qty
    calc["fill_price"] = fill_price
    calc["fill_message"] = fill_msg
    if success and filled_qty <= 0:
        calc["sl_note"] = ("Stop-loss NOT placed yet: order not filled (" + fill_state + "). "
                           "The 15:20 / 09:10 rearm will protect it once the position exists — or re-run /rearm after the fill.")
    calc["order_type"] = order_type
    calc["limit_price"] = order_price
    calc["slippage_cap"] = "+0.3% (Marketable Limit)"

    record = {
        "timestamp": now_ist,
        "symbol": symbol.upper(),
        "broker": target_broker.upper(),
        "product": product_label,
        "action": "BUY",
        "order_type": order_type,
        "limit_price": order_price,
        "quantity": calc["quantity"],
        "ltp": calc["ltp"],
        "exposure": calc["actual_exposure"],
        "stop_loss": calc["stop_loss"],
        "initial_stop_loss": calc["stop_loss"],  # original 1R stop; never overwritten by ratchets
        "sl_order_id": sl_order_id,
        "sl_status": "PLACED" if sl_placed else ("FAILED" if sl_error else ("DEFERRED_UNTIL_FILL" if (success and filled_qty <= 0) else "SKIPPED")),
        "fill_state": fill_state,
        "filled_quantity": filled_qty,
        "fill_price": fill_price,
        "risk_pct": calc["risk_pct"],
        "total_risk_inr": calc["total_risk_inr"],
        "mode": calc["mode_label"],
        "hard_gate_override": calc.get("hard_gate_override", False),
        "failed_hard_gates": calc.get("failed_hard_gates", []),
        "status": "PLACED" if success else "FAILED",
        "order_id": resp if success else None,
        "error": resp if not success else None
    }

    log_executed_order(record)

    # Instantly update tracked_holdings.json & in-memory cache to prevent double-pyramid race
    if success and filled_qty > 0:
        try:
            update_tracked_holding_on_fill(
                symbol=symbol,
                broker=target_broker,
                product=product_label,
                quantity=filled_qty,
                fill_price=fill_price or calc["ltp"],
                sl_price=calc.get("stop_loss", 0),
                target_price=calc.get("target"),
                entry_context=capture_entry_context(symbol, mode_label=calc.get("mode_label"), entry_path="engine_buy")
            )
        except Exception as e:
            print(f"Notice updating tracked holdings on fill: {e}")

    # Automatically add stock to watchlist.txt so scanner monitors it immediately
    try:
        from telegram_bot import read_watchlist_symbols, write_watchlist_symbols
        curr_syms = read_watchlist_symbols()
        if symbol.upper() not in curr_syms:
            curr_syms.append(symbol.upper())
            write_watchlist_symbols(curr_syms)
    except Exception:
        pass

    calc["order_id"] = resp if success else None
    calc["placed_at"] = now_ist
    calc["broker"] = target_broker.upper()
    calc["product_label"] = product_label

    return success, calc if success else resp


# ---------------------------------------------------------
# Multi-Broker Open Positions & Portfolio Retrieval
# ---------------------------------------------------------
def fetch_all_positions():
    """
    Fetches open positions across Upstox, Dhan, and Zerodha.
    Returns:
        positions: list of dicts with keys:
            symbol, broker, product, qty, avg_price, ltp, pnl, pnl_pct, exposure
        totals: dict with total_pnl, total_exposure, count
        broker_status: dict indicating which brokers were queried successfully
    """
    cfg = load_config()
    tracked_holdings = set()
    th_dates = {}
    th_f = SCRIPT_DIR / "tracked_holdings.json"
    if th_f.is_file():
        try:
            with open(th_f, "r", encoding="utf-8") as f:
                _th_raw = json.load(f)
            tracked_holdings = set(s.upper() for s in _th_raw.keys())
            th_dates = {k.upper(): str((v or {}).get("entry_date") or "") for k, v in _th_raw.items()}
        except Exception:
            pass
    ignored_symbols = set(s.upper() for s in cfg.get("ignored_symbols", ["MOTHERSON"]))
    _HOLDINGS_FAILED.clear()
    exit_marks = load_exit_markers()
    
    # Auto-expand swing tracking symbols to include logged trades and active journal open trades
    auto_swing_symbols = set(tracked_holdings)
    try:
        logged_trades = get_open_trades_from_logs()
        auto_swing_symbols.update(logged_trades.keys())
    except Exception:
        pass
    try:
        j_file = SCRIPT_DIR / "Journal.xlsx"
        if j_file.is_file():
            import openpyxl
            wb_j = openpyxl.load_workbook(j_file, data_only=True)
            if "Trade Journal" in wb_j.sheetnames:
                for r in list(wb_j["Trade Journal"].iter_rows(values_only=True))[1:]:
                    if r and len(r) > 10 and r[2] and "OPEN" in str(r[10]).upper():
                        auto_swing_symbols.add(str(r[2]).strip().upper())
    except Exception:
        pass
    # Symbols we already recorded an exit for must not be (re)discovered as swing holdings from stale broker listings
    if exit_marks:
        auto_swing_symbols = {s for s in auto_swing_symbols if not is_exit_marked(s, entry_date=th_dates.get(s), _markers=exit_marks)}

    all_pos = []
    broker_status = {}
    # Same-day SELLS of delivery holdings: (BROKER, SYMBOL) -> shares sold today. The brokers keep reporting the sold
    # holding (e.g. Dhan totalQty=201, availableQty=0 after a stop-out) until settlement, which made closed
    # positions look open (phantom slots/risk, trailing, even new stops for shares that no longer exist).
    day_sells = {}

    # 1. Dhan Positions
    dhan = cfg.get("dhan", {})
    d_token = dhan.get("access_token", "").strip()
    d_client = dhan.get("client_id", "").strip()
    if d_token and d_client:
        try:
            req = urllib.request.Request(
                "https://api.dhan.co/v2/positions",
                headers={
                    "access-token": d_token,
                    "client-id": d_client,
                    "Accept": "application/json"
                }
            )
            with urllib.request.urlopen(req, timeout=6) as resp:
                d_pos = json.loads(resp.read().decode())
                broker_status["dhan"] = f"OK ({len(d_pos)})"
                for p in d_pos:
                    net_qty = int(p.get("netQty", 0))
                    sym = p.get("tradingSymbol", "UNKNOWN").strip().upper()
                    if not sym or sym in ignored_symbols:
                        continue
                    prod_type = str(p.get("productType", "MTF")).upper()
                    if prod_type in ("CNC", "MTF") and net_qty < 0:
                        day_sells[("DHAN", sym)] = day_sells.get(("DHAN", sym), 0) + abs(net_qty)
                        continue
                    if net_qty > 0 and sym in exit_marks:
                        clear_exit_marker(sym)          # genuinely live again (new buy): the old exit record is stale
                        exit_marks = load_exit_markers()
                    if net_qty != 0:
                        buy_avg = float(p.get("buyAvg", 0) or p.get("costPrice", 0) or 0)
                        realized = float(p.get("realizedProfit", 0) or 0)
                        unrealized = float(p.get("unrealizedProfit", 0) or 0)
                        tot_pnl = realized + unrealized
                        # Estimate LTP from cost and unrealized pnl if available
                        ltp = buy_avg + (unrealized / net_qty) if net_qty != 0 and buy_avg > 0 else buy_avg
                        exposure = round(abs(net_qty) * ltp, 2)
                        pnl_pct = round((tot_pnl / (abs(net_qty) * buy_avg)) * 100, 2) if buy_avg > 0 else 0.0

                        all_pos.append({
                            "symbol": sym,
                            "broker": "DHAN",
                            "product": str(p.get("productType", "MTF")).upper(),
                            "qty": net_qty,
                            "avg_price": round(buy_avg, 2),
                            "ltp": round(ltp, 2),
                            "pnl": round(tot_pnl, 2),
                            "pnl_pct": pnl_pct,
                            "exposure": exposure,
                            "security_id": str(p.get("securityId", "")),
                            "exchange": p.get("exchangeSegment", "NSE_EQ"),
                            "position_type": p.get("positionType", "LONG")
                        })

                # Check Dhan holdings for designated swing positions
                if tracked_holdings:
                    try:
                        req_h = urllib.request.Request(
                            "https://api.dhan.co/v2/holdings",
                            headers={
                                "access-token": d_token,
                                "client-id": d_client,
                                "Accept": "application/json"
                            }
                        )
                        with urllib.request.urlopen(req_h, timeout=6) as resp_h:
                            d_holdings = json.loads(resp_h.read().decode())
                            if isinstance(d_holdings, list):
                                for h in d_holdings:
                                    sym = str(h.get("tradingSymbol", "")).strip().upper()
                                    if not sym or sym in ignored_symbols:
                                        continue
                                    qty = int(h.get("totalQty", 0))
                                    # Dhan holdings are NOT netted for same-day sells: subtract them (verified live:
                                    # MILKYMIST totalQty 201 / availableQty 0 with a -201 CNC day position).
                                    qty -= int(day_sells.get(("DHAN", sym), 0))
                                    # Persistent exit record (survives the next-session reset of day positions)
                                    if qty > 0 and is_exit_marked(sym, "DHAN", th_dates.get(sym), _markers=exit_marks):
                                        qty = 0
                                    # Sold holdings stay listed until settlement with availableQty = 0 (verified live:
                                    # MILKYMIST/KIMS/SAGILITY/PRAJIND all 0, every held position > 0). Zero sellable shares
                                    # is only a ghost if no SELL order is still working (a pending sell also blocks shares)
                                    # and the lookup succeeded (a failed lookup keeps the position live).
                                    _avail = h.get("availableQty")
                                    if qty > 0 and _avail is not None and int(_avail or 0) == 0:
                                        _pend = _pending_sell_orders_cached(sym, "dhan")
                                        if _pend is not None and len(_pend) == 0:
                                            qty = 0
                                    mtf_q = int(h.get("mtf_qty", 0) or 0)
                                    is_swing = (mtf_q > 0) or (sym in auto_swing_symbols)
                                    if is_swing and qty > 0 and not any(p["symbol"].upper() == sym and p["broker"] == "DHAN" for p in all_pos):
                                        if qty > 0:
                                            buy_avg = float(h.get("avgCostPrice", 0.0) or 0.0)
                                            ltp = float(h.get("lastTradedPrice", buy_avg) or buy_avg)
                                            tot_pnl = round((ltp - buy_avg) * qty, 2)
                                            pnl_pct = round(((ltp - buy_avg) / buy_avg) * 100, 2) if buy_avg > 0 else 0.0
                                            exposure = round(qty * ltp, 2)
                                            prod_type = "MTF" if (mtf_q > 0 or sym in ("TATACONSUM", "INDGN", "GRAPHITE")) else "CNC"
                                            all_pos.append({
                                                "symbol": sym,
                                                "broker": "DHAN",
                                                "product": prod_type,
                                                "qty": qty,
                                                "avg_price": round(buy_avg, 2),
                                                "ltp": round(ltp, 2),
                                                "pnl": round(tot_pnl, 2),
                                                "pnl_pct": pnl_pct,
                                                "exposure": exposure,
                                                "security_id": str(h.get("securityId", "")),
                                                "exchange": "NSE_EQ",
                                                "position_type": "LONG"
                                            })
                    except Exception:
                        _HOLDINGS_FAILED.add("dhan")   # holdings unknown this cycle: never infer exits from their absence
        except Exception as e:
            broker_status["dhan"] = f"Error ({e})"
    else:
        broker_status["dhan"] = "Not configured"

    # 2. Upstox Positions
    upstox = cfg.get("upstox", {})
    u_token = upstox.get("access_token", "").strip()
    if u_token:
        try:
            req = urllib.request.Request(
                "https://api.upstox.com/v2/portfolio/short-term-positions",
                headers={
                    "Authorization": f"Bearer {u_token}",
                    "Accept": "application/json",
                    "User-Agent": "Jarvis-Positions-Monitor"
                }
            )
            with urllib.request.urlopen(req, timeout=6) as resp:
                u_data = json.loads(resp.read().decode())
                u_pos = u_data.get("data", [])
                broker_status["upstox"] = f"OK ({len(u_pos)})"
                for p in u_pos:
                    net_qty = int(p.get("quantity", 0))
                    sym = p.get("trading_symbol", "UNKNOWN").strip().upper()
                    if not sym or sym in ignored_symbols:
                        continue
                    prod_type = str(p.get("product", "MTF")).upper()
                    if prod_type in ("CNC", "MTF", "D") and net_qty < 0:
                        day_sells[("UPSTOX", sym)] = day_sells.get(("UPSTOX", sym), 0) + abs(net_qty)
                        continue
                    if net_qty != 0:
                        avg_price = float(p.get("average_price", 0) or 0)
                        pnl = float(p.get("pnl", 0) or 0)
                        ltp = float(p.get("last_price", 0) or avg_price)
                        exposure = round(abs(net_qty) * ltp, 2)
                        pnl_pct = round((pnl / (abs(net_qty) * avg_price)) * 100, 2) if avg_price > 0 else 0.0

                        all_pos.append({
                            "symbol": sym,
                            "broker": "UPSTOX",
                            "product": str(p.get("product", "MTF")).upper(),
                            "qty": net_qty,
                            "avg_price": round(avg_price, 2),
                            "ltp": round(ltp, 2),
                            "pnl": round(pnl, 2),
                            "pnl_pct": pnl_pct,
                            "exposure": exposure,
                            "instrument_token": str(p.get("instrument_token", "")),
                            "exchange": p.get("exchange", "NSE_EQ")
                        })

                # Check Upstox long-term holdings for carry-forward swing trades
                try:
                    req_uh = urllib.request.Request(
                        "https://api.upstox.com/v2/portfolio/long-term-holdings",
                        headers={
                            "Authorization": f"Bearer {u_token}",
                            "Accept": "application/json",
                            "User-Agent": "Jarvis-Positions-Monitor"
                        }
                    )
                    with urllib.request.urlopen(req_uh, timeout=6) as resp_uh:
                        uh_data = json.loads(resp_uh.read().decode())
                        uh_holdings = uh_data.get("data", [])
                        for h in uh_holdings:
                            sym = str(h.get("trading_symbol", "")).strip().upper()
                            if not sym or sym in ignored_symbols:
                                continue
                            if (sym in auto_swing_symbols) and not any(p["symbol"].upper() == sym and p["broker"] == "UPSTOX" for p in all_pos):
                                qty = int(h.get("quantity", 0) or 0)
                                # Fully sold today (stop-out/exit) but still listed until settlement => closed.
                                # Only a FULL sell is netted here: whether Upstox already nets partial sells is unverified.
                                if qty > 0 and int(day_sells.get(("UPSTOX", sym), 0)) >= qty:
                                    qty = 0
                                if qty > 0 and is_exit_marked(sym, "UPSTOX", th_dates.get(sym), _markers=exit_marks):
                                    qty = 0
                                if qty > 0:
                                    avg_price = float(h.get("average_price", 0.0) or 0.0)
                                    ltp = float(h.get("last_price", avg_price) or avg_price)
                                    tot_pnl = float(h.get("pnl", 0.0) or round((ltp - avg_price) * qty, 2))
                                    pnl_pct = round((tot_pnl / (qty * avg_price)) * 100, 2) if avg_price > 0 else 0.0
                                    exposure = round(qty * ltp, 2)
                                    all_pos.append({
                                        "symbol": sym,
                                        "broker": "UPSTOX",
                                        "product": "CNC",
                                        "qty": qty,
                                        "avg_price": round(avg_price, 2),
                                        "ltp": round(ltp, 2),
                                        "pnl": round(tot_pnl, 2),
                                        "pnl_pct": pnl_pct,
                                        "exposure": exposure,
                                        "exchange": "NSE_EQ",
                                        "instrument_token": str(h.get("instrument_token", "")),
                                        "position_type": "LONG"
                                    })
                except Exception:
                    _HOLDINGS_FAILED.add("upstox")
        except Exception as e:
            broker_status["upstox"] = f"Error ({e})"
    else:
        broker_status["upstox"] = "Not configured"

    # 3. Zerodha Kite Positions
    zerodha = cfg.get("zerodha", {})
    z_key = zerodha.get("api_key", "").strip()
    z_token = zerodha.get("access_token", "").strip()
    if z_key and z_token:
        try:
            req = urllib.request.Request(
                "https://api.kite.trade/portfolio/positions",
                headers={
                    "X-Kite-Version": "3",
                    "Authorization": f"token {z_key}:{z_token}"
                }
            )
            with urllib.request.urlopen(req, timeout=6) as resp:
                z_data = json.loads(resp.read().decode())
                z_pos = z_data.get("data", {}).get("net", [])
                broker_status["zerodha"] = f"OK ({len(z_pos)})"
                for p in z_pos:
                    net_qty = int(p.get("quantity", 0))
                    sym = p.get("tradingsymbol", "UNKNOWN").strip().upper()
                    if not sym or sym in ignored_symbols:
                        continue
                    prod_type = str(p.get("product", "CNC")).upper()
                    seg = str(p.get("segment", "CASH")).upper()
                    # In Indian cash equity, retail swing positions are strictly LONG.
                    # Negative quantity in CNC/MTF represents an intraday sale/exit of a holding
                    # awaiting EOD settlement (e.g. MOTHERSON GTT triggered -> quantity: -501).
                    if (prod_type in ("CNC", "MTF") or seg == "CASH") and net_qty < 0:
                        day_sells[("ZERODHA", sym)] = day_sells.get(("ZERODHA", sym), 0) + abs(net_qty)
                        continue
                    if net_qty != 0:
                        avg_price = float(p.get("average_price", 0) or 0)
                        pnl = float(p.get("pnl", 0) or 0)
                        ltp = float(p.get("last_price", 0) or avg_price)
                        exposure = round(abs(net_qty) * ltp, 2)
                        pnl_pct = round((pnl / (abs(net_qty) * avg_price)) * 100, 2) if avg_price > 0 else 0.0

                        all_pos.append({
                            "symbol": sym,
                            "broker": "ZERODHA",
                            "product": str(p.get("product", "CNC")).upper(),
                            "qty": net_qty,
                            "avg_price": round(avg_price, 2),
                            "ltp": round(ltp, 2),
                            "pnl": round(pnl, 2),
                            "pnl_pct": pnl_pct,
                            "exposure": exposure,
                            "exchange": p.get("exchange", "NSE"),
                            "instrument_token": str(p.get("instrument_token", ""))
                        })

                # Check Zerodha holdings for designated swing positions
                if tracked_holdings:
                    try:
                        req_h = urllib.request.Request(
                            "https://api.kite.trade/portfolio/holdings",
                            headers={
                                "X-Kite-Version": "3",
                                "Authorization": f"token {z_key}:{z_token}"
                            }
                        )
                        with urllib.request.urlopen(req_h, timeout=6) as resp_h:
                            z_hdata = json.loads(resp_h.read().decode())
                            z_holdings = z_hdata.get("data", [])
                            for h in z_holdings:
                                sym = str(h.get("tradingsymbol", "")).strip().upper()
                                if not sym or sym in ignored_symbols:
                                    continue
                                cnc_q = int(h.get("quantity", 0)) + int(h.get("t1_quantity", 0))
                                mtf_q = int(h.get("mtf", {}).get("quantity", 0) or 0) if isinstance(h.get("mtf"), dict) else 0
                                qty = cnc_q + mtf_q
                                # Fully sold today but still listed until settlement => closed (full sells only, see Upstox note)
                                if qty > 0 and int(day_sells.get(("ZERODHA", sym), 0)) >= qty:
                                    qty = 0
                                if qty > 0 and is_exit_marked(sym, "ZERODHA", th_dates.get(sym), _markers=exit_marks):
                                    qty = 0
                                is_swing = (mtf_q > 0) or (sym in auto_swing_symbols)
                                if is_swing and qty > 0 and not any(p["symbol"].upper() == sym and p["broker"] == "ZERODHA" for p in all_pos):
                                    prod_type = "MTF" if mtf_q > 0 else "CNC"
                                    avg_price = float(h.get("average_price", 0.0) or 0.0)
                                    ltp = float(h.get("last_price", avg_price) or avg_price)
                                    tot_pnl = float(h.get("pnl", 0.0) or round((ltp - avg_price) * qty, 2))
                                    pnl_pct = round((tot_pnl / (qty * avg_price)) * 100, 2) if avg_price > 0 else 0.0
                                    exposure = round(qty * ltp, 2)
                                    all_pos.append({
                                    "symbol": sym,
                                    "broker": "ZERODHA",
                                    "product": prod_type,
                                    "qty": qty,
                                    "avg_price": round(avg_price, 2),
                                    "ltp": round(ltp, 2),
                                    "pnl": round(tot_pnl, 2),
                                    "pnl_pct": pnl_pct,
                                    "exposure": exposure,
                                    "exchange": h.get("exchange", "NSE"),
                                    "instrument_token": str(h.get("instrument_token", "")),
                                    "position_type": "LONG"
                                    })
                    except Exception:
                        _HOLDINGS_FAILED.add("zerodha")
        except Exception as e:
            broker_status["zerodha"] = f"Error ({e})"
    else:
        broker_status["zerodha"] = "Not configured"

    # 3.9 Reconcile with Journal.xlsx to guarantee ALL previous open positions are always present
    # Even if a broker API token expired overnight or returned an error,
    # previous days' open swing positions stored in Journal.xlsx are NEVER dropped!
    try:
        from datetime import date, datetime
        j_path = SCRIPT_DIR / "Journal.xlsx"
        if j_path.is_file():
            import openpyxl
            wb_j = openpyxl.load_workbook(j_path, data_only=True)
            if "Trade Journal" in wb_j.sheetnames:
                ws_j = wb_j["Trade Journal"]
                for r in list(ws_j.iter_rows(values_only=True))[1:]:
                    if not r or len(r) < 11:
                        continue
                    sym = str(r[2] or "").strip().upper()
                    status = str(r[10] or "").upper()
                    if sym and "OPEN" in status and sym not in ignored_symbols:
                        # Determine originating broker
                        col22 = str(r[21] if len(r) > 21 else "").upper()
                        b_name = "ZERODHA" if "ZERODHA" in col22 else ("DHAN" if "DHAN" in col22 else ("UPSTOX" if "UPSTOX" in col22 else "BROKER"))
                        b_key = b_name.lower()

                        # BROKER TRUTH GUARD:
                        # If the broker's API is currently connected and healthy (status starts with 'OK'),
                        # then the broker API is the authoritative source of truth.
                        # Missing from live broker positions means the trade has already been CLOSED/EXITED!
                        # We must NEVER resurrect closed trades into active surveillance or dashboard!
                        if b_key in broker_status and broker_status[b_key].startswith("OK") and b_key not in _HOLDINGS_FAILED:
                            continue
                        if b_key == "broker":
                            any_ok = any(st.startswith("OK") for st in broker_status.values())
                            any_err = any(st.startswith("Error") for st in broker_status.values())
                            if any_ok and not any_err:
                                continue

                        # If not already returned by live broker API, preserve it from Journal
                        if not any(p["symbol"].upper() == sym for p in all_pos):
                            entry_p = float(r[4] or 0)
                            sl_p = float(r[5] or 0)
                            tgt_p = float(r[6] or 0)
                            qty = int(float(r[7] or 0))
                            if qty > 0 and entry_p > 0:
                                prod_name = "MTF" if "MTF" in col22 else "CNC"
                                
                                q, _ = fetch_live_quote(sym)
                                ltp = float(q.get("ltp", 0) or entry_p) if q else entry_p
                                pnl = round((ltp - entry_p) * qty, 2)
                                pnl_pct = round(((ltp - entry_p) / entry_p) * 100, 2)
                                exposure = round(qty * ltp, 2)
                                
                                entry_dt = r[1]
                                holding_days = 1
                                if entry_dt:
                                    if hasattr(entry_dt, "date"):
                                        holding_days = count_trading_days(entry_dt.date(), date.today())
                                    elif isinstance(entry_dt, str):
                                        try:
                                            d_parsed = datetime.strptime(entry_dt[:10], "%Y-%m-%d").date()
                                            holding_days = count_trading_days(d_parsed, date.today())
                                        except Exception:
                                            pass

                                all_pos.append({
                                    "symbol": sym,
                                    "broker": b_name,
                                    "product": prod_name,
                                    "qty": qty,
                                    "avg_price": round(entry_p, 2),
                                    "ltp": round(ltp, 2),
                                    "pnl": round(pnl, 2),
                                    "pnl_pct": pnl_pct,
                                    "exposure": exposure,
                                    "stop_loss": sl_p,
                                    "target": tgt_p,
                                    "source": "JOURNAL (Carried Forward)",
                                    "entry_date": str(entry_dt or ""),
                                    "holding_days": holding_days,
                                    "exchange": "NSE"
                                })
    except Exception as ex_j:
        print(f"Notice reconciling journal open positions in fetch_all_positions: {ex_j}")

    # 4. Enrich positions with active Stop-Loss & Value at Risk (VaR)
    logged_trades = get_open_trades_from_logs()
    total_var = 0.0

    for p in all_pos:
        sym_u = p["symbol"].upper()
        buy_avg = float(p.get("avg_price", 0) or 0)
        qty = int(p.get("qty", 0) or 0)
        is_short = qty < 0
        log_meta = logged_trades.get(sym_u, {})
        sl = float(log_meta.get("stop_loss", 0) or p.get("stop_loss", 0) or 0)

        # Fallback structural SL if not logged
        if sl <= 0 and buy_avg > 0:
            if is_short:
                if "CE" in sym_u or "PE" in sym_u or "NIFTY" in sym_u:
                    sl = round(buy_avg * 1.30, 2)
                else:
                    sl = round(buy_avg * 1.025, 2)
            else:
                if "CE" in sym_u or "PE" in sym_u or "NIFTY" in sym_u:
                    sl = round(buy_avg * 0.70, 2)
                else:
                    sl = round(buy_avg * 0.975, 2)

        if is_short:
            # For short positions: SL is above entry. Risk is (sl - buy_avg) * abs(qty).
            # Breakeven / risk-free is reached when SL has been trailed to <= entry.
            if sl <= buy_avg and sl > 0:
                var_inr = 0.0
                var_pct = 0.0
            else:
                var_inr = max(0.0, round((sl - buy_avg) * abs(qty), 2)) if buy_avg > 0 else 0.0
                var_pct = round(((sl - buy_avg) / buy_avg) * 100, 2) if buy_avg > 0 else 0.0
        else:
            # For long positions: SL is below entry. Risk is (buy_avg - sl) * qty.
            # Breakeven / risk-free is reached when SL has been trailed to >= entry.
            if sl >= buy_avg and buy_avg > 0:
                var_inr = 0.0
                var_pct = 0.0
            else:
                var_inr = max(0.0, round((buy_avg - sl) * qty, 2)) if buy_avg > 0 else 0.0
                var_pct = round(((buy_avg - sl) / buy_avg) * 100, 2) if buy_avg > 0 else 0.0

        p["stop_loss"] = sl
        p["value_at_risk"] = var_inr
        p["var_pct"] = var_pct
        p["is_risk_free"] = bool(var_inr <= 0)
        p["is_short"] = is_short
        p["position_type"] = "SHORT" if is_short else "LONG"
        if "holding_days" not in p:
            e_dt_str = log_meta.get("date") or log_meta.get("timestamp")
            if e_dt_str:
                try:
                    d_parsed = datetime.strptime(str(e_dt_str)[:10], "%Y-%m-%d").date()
                    p["holding_days"] = count_trading_days(d_parsed, date.today())
                    p["entry_date"] = str(e_dt_str)[:10]
                except Exception:
                    p["holding_days"] = 0
            else:
                p["holding_days"] = 0
        total_var += var_inr

    total_pnl = sum(p["pnl"] for p in all_pos)
    total_exposure = sum(p["exposure"] for p in all_pos)
    total_var_pct = round((total_var / total_exposure) * 100, 2) if total_exposure > 0 else 0.0

    totals = {
        "count": len(all_pos),
        "total_pnl": round(total_pnl, 2),
        "total_exposure": round(total_exposure, 2),
        "total_var": round(total_var, 2),
        "total_var_pct": total_var_pct
    }

    return all_pos, totals, broker_status


def execute_broker_exit(symbol, broker=None, exit_qty=None, qty_ratio="all"):
    """
    Executes a market exit order (SELL for long, BUY for short) for an open position across Dhan, Upstox, or Zerodha.
    Args:
        symbol: trading symbol (e.g. 'ABDL', 'MOTHERSON', 'NSE')
        broker: optional broker filter ('DHAN', 'UPSTOX', 'ZERODHA')
        exit_qty: explicit integer quantity to exit (optional)
        qty_ratio: 'all' (100%), 'half' (50%), or int
    Returns:
        (success: bool, result: dict or str)
    """
    cfg = load_config()
    all_pos, totals, _ = fetch_all_positions()

    sym_raw = symbol.strip().upper()
    sym_clean = resolve_symbol(sym_raw) or sym_raw

    # EXACT symbol match only. The old prefix matching (either direction) meant '/exit AARTI' could sell
    # AARTIDRUGS or AARTIPHARM, or 'BEL' could sell BELRISE — with a MARKET order.
    matches = [p for p in all_pos
               if _symbol_matches(sym_clean, p["symbol"]) or _symbol_matches(sym_raw, p["symbol"])]
    if broker:
        matches = [p for p in matches if p["broker"].upper() == broker.strip().upper()]
    matches = [p for p in matches if int(p.get("qty", 0) or 0) != 0]

    if not matches:
        b_str = f" on {broker}" if broker else ""
        near = sorted({p["symbol"].upper() for p in all_pos
                       if p["symbol"].upper().startswith(sym_clean) or sym_clean.startswith(p["symbol"].upper())})
        hint = f" Did you mean: {', '.join(near)}? (type the full symbol)" if near else ""
        return False, f"No open position found for {symbol}{b_str}.{hint}"
    if len(matches) > 1 and not broker:
        held_on = ", ".join(f"{p['broker']} ({p['qty']} shs)" for p in matches)
        return False, f"{sym_clean} is held on several brokers: {held_on}. Specify the broker so the right one is sold."
    target_pos = matches[0]

    net_qty = target_pos["qty"]
    if net_qty == 0:
        return False, f"Position for {target_pos['symbol']} has 0 quantity."

    trans_type = "SELL" if net_qty > 0 else "BUY"
    abs_qty = abs(net_qty)

    if exit_qty is not None and int(exit_qty) > 0:
        actual_exit_qty = min(abs_qty, int(exit_qty))
    elif str(qty_ratio).lower() in ("half", "50%", "50"):
        actual_exit_qty = max(1, abs_qty // 2)
    else:
        actual_exit_qty = abs_qty

    b = target_pos["broker"].upper()
    prod = target_pos.get("product", "MTF")

    # A stop that TRIGGERED but did not fill (price gapped below its limit) leaves a plain pending SELL that locks the
    # shares — a new market exit would be rejected. The user is explicitly exiting, so cancel those pending sells first.
    if trans_type == "SELL" and is_market_open():
        stuck = list_open_sell_orders(target_pos["symbol"], b)
        if stuck:
            cancelled_pending, failed_pending = [], []
            for so in stuck:
                ok_c, _m = cancel_broker_order(b.lower(), so["order_id"])
                (cancelled_pending if ok_c else failed_pending).append(so["order_id"])
            if failed_pending:
                return False, (f"{target_pos['symbol']} has a pending SELL order ({', '.join(failed_pending)}) that could not be "
                               f"cancelled, so a market exit would be rejected. Cancel it in the broker app, then /exit again.")
            time.sleep(1.0)
            target_pos["pending_sells_cancelled"] = cancelled_pending

    # 1. Dhan Exit
    if b == "DHAN":
        dhan = cfg.get("dhan", {})
        client_id = dhan.get("client_id", "").strip()
        token = dhan.get("access_token", "").strip()
        if not client_id or not token:
            return False, "Dhan credentials missing in config_credentials.json"

        sec_id = target_pos.get("security_id") or resolve_dhan_security_id(target_pos["symbol"])
        if not sec_id:
            return False, f"Could not find securityId for {target_pos['symbol']} on Dhan"

        exch_seg = target_pos.get("exchange", "NSE_EQ")
        if not exch_seg:
            exch_seg = "NSE_EQ"

        payload = {
            "dhanClientId": client_id,
            "transactionType": trans_type,
            "exchangeSegment": exch_seg,
            "productType": prod if prod in ("MTF", "CNC", "MARGIN", "INTRADAY") else "MTF",
            "orderType": "MARKET",
            "validity": "DAY",
            "securityId": str(sec_id),
            "quantity": int(actual_exit_qty),
            "price": 0.0,
            "triggerPrice": 0.0,
            "afterMarketOrder": False
        }

        req = urllib.request.Request(
            "https://api.dhan.co/v2/orders",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "access-token": token,
                "client-id": client_id,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "Jarvis-Order-Engine"
            }
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode())
                order_id = data.get("orderId")
                status = data.get("orderStatus", "SUBMITTED")
                if order_id:
                    return _finalize_exit(target_pos, order_id, status, actual_exit_qty, abs_qty, prod, trans_type)
                err = data.get("errorMessage") or data.get("message") or "Order failed"
                return False, f"Dhan error: {err}"
        except urllib.error.HTTPError as he:
            try:
                err_data = json.loads(he.read().decode())
                msg = err_data.get("errorMessage") or err_data.get("message") or str(he)
                return False, f"Dhan HTTP {he.code}: {msg}"
            except Exception:
                return False, f"Dhan HTTP {he.code}: {he.reason}"
        except Exception as e:
            return False, f"Dhan exit error: {str(e)}"

    # 2. Zerodha Exit
    elif b == "ZERODHA":
        zerodha = cfg.get("zerodha", {})
        api_key = zerodha.get("api_key", "").strip()
        token = zerodha.get("access_token", "").strip()
        if not api_key or not token:
            return False, "Zerodha credentials missing in config_credentials.json"

        exch = target_pos.get("exchange", "NSE")
        payload = {
            "tradingsymbol": target_pos["symbol"],
            "exchange": exch,
            "transaction_type": trans_type,
            "order_type": "MARKET",
            "quantity": int(actual_exit_qty),
            "product": prod if prod in ("CNC", "MIS", "MTF", "NRML") else "CNC",
            "validity": "DAY",
            "tag": "JarvisExit"
        }

        req_data = urllib.parse.urlencode(payload).encode("utf-8")
        req = urllib.request.Request(
            "https://api.kite.trade/orders/regular",
            data=req_data,
            method="POST",
            headers={
                "X-Kite-Version": "3",
                "Authorization": f"token {api_key}:{token}",
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "Jarvis-Order-Engine"
            }
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode())
                if data.get("status") == "success":
                    order_id = data.get("data", {}).get("order_id", "N/A")
                    return _finalize_exit(target_pos, order_id, "SUBMITTED", actual_exit_qty, abs_qty, prod, trans_type)
                return False, data.get("message", "Zerodha exit failed")
        except urllib.error.HTTPError as he:
            try:
                err_data = json.loads(he.read().decode())
                return False, err_data.get("message", f"Zerodha HTTP {he.code}: {he.reason}")
            except Exception:
                return False, f"Zerodha HTTP {he.code}: {he.reason}"
        except Exception as e:
            return False, f"Zerodha exit error: {str(e)}"

    # 3. Upstox Exit
    elif b == "UPSTOX":
        upstox = cfg.get("upstox", {})
        token = upstox.get("access_token", "").strip()
        if not token:
            return False, "Upstox token missing in config_credentials.json"

        instrument_token = target_pos.get("instrument_token")
        if not instrument_token:
            instrument_token = resolve_instrument_key(target_pos["symbol"])
            if not instrument_token:
                return False, f"Could not map Upstox instrument key for {target_pos['symbol']}"

        upstox_product = "MTF" if prod == "MTF" else ("D" if prod in ("CNC", "DELIVERY") else "I")

        payload = {
            "quantity": int(actual_exit_qty),
            "product": upstox_product,
            "validity": "DAY",
            "price": 0.0,
            "tag": "JarvisExit",
            "instrument_token": instrument_token,
            "order_type": "MARKET",
            "transaction_type": trans_type,
            "disclosed_quantity": 0,
            "trigger_price": 0.0,
            "is_amo": False
        }

        req = urllib.request.Request(
            "https://api.upstox.com/v2/order/place",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "Mozilla/5.0"
            }
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode())
                if data.get("status") == "success":
                    order_id = data.get("data", {}).get("order_id", "N/A")
                    return _finalize_exit(target_pos, order_id, "SUBMITTED", actual_exit_qty, abs_qty, prod, trans_type)
                errors = data.get("errors", [])
                err = errors[0].get("message") if errors else (data.get("message") or "Exit failed")
                return False, f"Upstox error: {err}"
        except urllib.error.HTTPError as he:
            try:
                err_data = json.loads(he.read().decode())
                errors = err_data.get("errors", [])
                err = errors[0].get("message") if errors else (err_data.get("message") or str(he))
                return False, f"Upstox HTTP {he.code}: {err}"
            except Exception:
                return False, f"Upstox HTTP {he.code}: {he.reason}"
        except Exception as e:
            return False, f"Upstox exit error: {str(e)}"

    return False, f"Unsupported broker: {b}"


# ---------------------------------------------------------
def find_broker_sell_fill(broker, symbol):
    """
    Read-only: finds today's executed SELL orders for `symbol` in the broker's day order book (this is where a
    triggered GTT / Forever stop shows up). Returns {"qty", "avg_price", "orders"} (quantity-weighted) or None.
    """
    b = (broker or "").lower()
    sym = (symbol or "").strip().upper()
    cfg = load_config()
    rows = []  # (qty, price)
    try:
        if b == "dhan":
            dh = cfg.get("dhan", {})
            req = urllib.request.Request("https://api.dhan.co/v2/orders", headers={
                "access-token": dh.get("access_token", "").strip(), "client-id": dh.get("client_id", "").strip(),
                "Accept": "application/json", "User-Agent": "Jarvis-Order-Engine"})
            with urllib.request.urlopen(req, timeout=8) as r:
                data = json.loads(r.read().decode())
            for o in (data if isinstance(data, list) else []):
                ts_ = str(o.get("tradingSymbol", "")).upper()
                if str(o.get("transactionType", "")).upper() == "SELL" and str(o.get("orderStatus", "")).upper() in ("TRADED", "PART_TRADED") \
                        and (ts_ == sym or ts_.startswith(sym + "-")):
                    q = int(o.get("filledQty") or 0)
                    if q > 0:
                        rows.append((q, float(o.get("averageTradedPrice") or 0)))
        elif b == "upstox":
            tok = cfg.get("upstox", {}).get("access_token", "").strip()
            req = urllib.request.Request("https://api.upstox.com/v2/order/retrieve-all", headers={
                "Authorization": f"Bearer {tok}", "Accept": "application/json", "User-Agent": "Jarvis-Order-Engine"})
            with urllib.request.urlopen(req, timeout=8) as r:
                data = json.loads(r.read().decode()).get("data") or []
            for o in data:
                if str(o.get("transaction_type", "")).upper() == "SELL" and str(o.get("trading_symbol", "")).upper() == sym \
                        and str(o.get("status", "")).lower() in ("complete", "partially filled", "partial"):
                    q = int(o.get("filled_quantity") or 0)
                    if q > 0:
                        rows.append((q, float(o.get("average_price") or 0)))
        elif b == "zerodha":
            kt = cfg.get("zerodha", {})
            req = urllib.request.Request("https://api.kite.trade/orders", headers={
                "X-Kite-Version": "3", "Authorization": f"token {kt.get('api_key','').strip()}:{kt.get('access_token','').strip()}",
                "User-Agent": "Jarvis-Order-Engine"})
            with urllib.request.urlopen(req, timeout=8) as r:
                data = json.loads(r.read().decode()).get("data") or []
            for o in data:
                if str(o.get("transaction_type", "")).upper() == "SELL" and str(o.get("tradingsymbol", "")).upper() == sym \
                        and str(o.get("status", "")).upper() == "COMPLETE":
                    q = int(o.get("filled_quantity") or 0)
                    if q > 0:
                        rows.append((q, float(o.get("average_price") or 0)))
    except Exception as e:
        print(f"Notice looking up SELL fills for {sym} on {b}: {e}")
        return None
    rows = [(q, p) for q, p in rows if p > 0]
    if not rows:
        return None
    tq = sum(q for q, _ in rows)
    return {"qty": tq, "avg_price": round(sum(q * p for q, p in rows) / tq, 4), "orders": len(rows)}


def _log_reconciled_exit(sym, broker, meta, exit_price, exit_qty, source):
    """Writes ONE EXIT row (with realized P&L) for a broker-side stop-out so the daily kill switch can see it."""
    today = get_ist_now().strftime("%Y-%m-%d")
    try:
        if ORDERS_LOG_FILE.is_file():
            with open(ORDERS_LOG_FILE, "r", encoding="utf-8") as f:
                for o in json.load(f):
                    if (str(o.get("symbol", "")).upper() == sym and str(o.get("action", "")).upper() == "EXIT"
                            and str(o.get("status", "")).upper() == "EXITED_GTT" and str(o.get("timestamp", ""))[:10] == today):
                        return None  # already logged today
    except Exception:
        pass
    entry = float(meta.get("entry_price") or 0)
    pnl = round((float(exit_price) - entry) * int(exit_qty), 2) if entry > 0 and exit_price > 0 else 0.0
    rec = {
        "timestamp": get_ist_now().strftime("%Y-%m-%d %H:%M:%S IST"),
        "symbol": sym, "broker": str(broker).upper(), "action": "EXIT", "status": "EXITED_GTT",
        "quantity": int(exit_qty), "remaining_qty": 0,
        "entry_price": entry, "exit_price": round(float(exit_price), 2), "pnl": pnl,
        "exit_source": source,  # "broker_fill" (actual) or "estimated_from_stop"
        "notes": f"Broker-side stop executed ({source})"
    }
    log_executed_order(rec)
    return rec


def reconcile_and_prune_exited_holdings(live_pos, broker_status):
    """
    Auto-prunes exited positions from tracked_holdings.json, orders_log.json,
    and config_credentials.json. If a broker is online and healthy, any previously
    tracked symbol for that broker that is NOT in live_pos has been closed/exited.
    """
    live_symbols_by_broker = {}
    for p in live_pos:
        b = str(p.get("broker", "")).upper()
        s = str(p.get("symbol", "")).upper()
        if b and s:
            live_symbols_by_broker.setdefault(b, set()).add(s)

    # 1. Prune tracked_holdings.json
    th_file = SCRIPT_DIR / "tracked_holdings.json"
    if th_file.is_file():
        try:
            with open(th_file, "r", encoding="utf-8") as f:
                th_data = json.load(f)
            modified = False
            for sym, meta in list(th_data.items()):
                b = str(meta.get("broker", "")).upper()
                b_key = b.lower()
                if b_key in _HOLDINGS_FAILED:
                    # The holdings lookup failed this cycle, so a swing position missing from live_pos may only be
                    # missing from that failed lookup. Never infer an exit (and fake a post-mortem) from it.
                    continue
                if b_key in broker_status and broker_status[b_key].startswith("OK"):
                    live_syms = live_symbols_by_broker.get(b, set())
                    if sym.upper() in live_syms:
                        if meta.pop("_absent_count", None) is not None:
                            modified = True  # position is back / was a blip: reset the miss counter
                    else:
                        # Look for the real SELL execution (triggered GTT) — gives actual exit price and quantity.
                        fill = find_broker_sell_fill(b_key, sym)
                        # An "OK" broker answer that lists NO positions at all is also what a half-broken
                        # session/token returns. Without a confirming SELL fill, require two consecutive misses
                        # before treating the position as closed.
                        if not fill and not live_symbols_by_broker.get(b):
                            misses = int(meta.get("_absent_count", 0) or 0) + 1
                            if misses < 2:
                                meta["_absent_count"] = misses
                                modified = True
                                print(f"⚠️ {sym} ({b}) missing from an empty broker position list — holding for confirmation ({misses}/2)")
                                continue
                        est_p = float(meta.get("sl") or meta.get("recommended_sl") or meta.get("entry_price") or 0.0)
                        ex_p = float(fill["avg_price"]) if fill else est_p
                        ex_q = int(fill["qty"]) if fill else int(meta.get("qty", 1) or 1)
                        src = "broker_fill" if fill else "estimated_from_stop"
                        try:
                            _log_reconciled_exit(sym.upper(), b, meta, ex_p, ex_q, src)
                        except Exception as ex_log:
                            print(f"Notice logging reconciled exit for {sym}: {ex_log}")
                        try:
                            from trade_post_mortem import record_trade_post_mortem
                            record_trade_post_mortem(
                                symbol=sym,
                                exit_price=ex_p,
                                exit_qty=ex_q,
                                exit_reason=None,  # will resolve automatically from meta's last_trail_rule
                                broker=b,
                                notes=f"Auto-reconciled: broker-side stop executed on {b} ({src})",
                                meta=meta,
                                exit_source=src
                            )
                        except Exception as ex_pm:
                            print(f"Notice logging post-mortem in reconcile_and_prune_exited_holdings: {ex_pm}")
                        del th_data[sym]
                        modified = True
                        mark_symbol_exited(sym, b, ex_q, ex_p, src)   # persistent: stops the ghost from coming back after the day-positions reset
                        print(f"🧹 Auto-pruned exited holding {sym} ({b}) from tracked_holdings.json [{src} @ {ex_p}]")
            if modified:
                atomic_write_json(th_file, th_data)
        except Exception as e:
            print(f"Notice pruning tracked_holdings: {e}")

    # 2. Mark exited orders in orders_log.json
    still_tracked = set()
    try:
        if th_file.is_file():
            with open(th_file, "r", encoding="utf-8") as f:
                still_tracked = set(k.upper() for k in json.load(f).keys())
    except Exception:
        pass
    if ORDERS_LOG_FILE.is_file():
        try:
            with open(ORDERS_LOG_FILE, "r", encoding="utf-8") as f:
                orders = json.load(f)
            modified = False
            for o in orders:
                sym = str(o.get("symbol", "")).upper()
                b = str(o.get("broker", "")).upper()
                b_key = b.lower()
                status = str(o.get("status", "")).upper()
                action = str(o.get("action", "")).upper()
                if status in ("PLACED", "SUBMITTED") and action == "BUY":
                    if b_key in broker_status and broker_status[b_key].startswith("OK") and b_key not in _HOLDINGS_FAILED:
                        live_syms = live_symbols_by_broker.get(b, set())
                        if sym not in live_syms:
                            if not live_syms and sym in still_tracked:
                                continue  # empty broker list and holding still awaiting confirmation (see step 1)
                            o["status"] = "EXITED"
                            o["notes"] = f"Auto-reconciled: position closed on {b} broker"
                            modified = True
                            print(f"🧹 Marked exited order for {sym} ({b}) in orders_log.json")
            if modified:
                # re-read right before writing so rows appended meanwhile (e.g. the EXIT row above) are kept
                with open(ORDERS_LOG_FILE, "r", encoding="utf-8") as f:
                    fresh = json.load(f)
                done = {(str(o.get("symbol", "")).upper(), str(o.get("broker", "")).upper(), str(o.get("timestamp", "")))
                        for o in orders if str(o.get("status", "")).upper() == "EXITED"}
                for o in fresh:
                    if (str(o.get("symbol", "")).upper(), str(o.get("broker", "")).upper(), str(o.get("timestamp", ""))) in done \
                            and str(o.get("action", "")).upper() == "BUY" and str(o.get("status", "")).upper() in ("PLACED", "SUBMITTED"):
                        o["status"] = "EXITED"
                        o["notes"] = "Auto-reconciled: position closed on broker"
                atomic_write_json(ORDERS_LOG_FILE, fresh)
        except Exception as e:
            print(f"Notice pruning orders_log: {e}")

# Trailing Stop-Loss & Risk Breakeven Recommendation Engine
# ---------------------------------------------------------
def get_open_trades_from_logs():
    """
    Reads open trades from orders_log.json, Journal.xlsx, and TradeTrackerPro.xlsx.
    Returns: dict keyed by uppercase symbol with trade metadata (entry, sl, target, qty, date, etc.)
    """
    logged_trades = {}

    # 1. Check orders_log.json
    if ORDERS_LOG_FILE.is_file():
        try:
            with open(ORDERS_LOG_FILE, "r", encoding="utf-8") as f:
                orders = json.load(f)
            for o in orders:
                sym = str(o.get("symbol", "")).upper()
                action = str(o.get("action", "")).upper()
                status = str(o.get("status", "")).upper()
                if not sym:
                    continue
                # Overnight/auto-rearm bookkeeping rows are logged with action "SELL" but are NOT exits —
                # reading them as exits dropped the open trade (and its original stop) from the logs.
                if status == "REARMED":
                    continue
                if action in ("EXIT", "SELL"):
                    rem_qty = int(o.get("remaining_qty", 0) or 0)
                    sell_qty = int(o.get("quantity", 0) or 0)
                    if sym in logged_trades:
                        if rem_qty <= 0 or sell_qty >= logged_trades[sym]["qty"]:
                            logged_trades.pop(sym, None)
                        else:
                            logged_trades[sym]["qty"] -= sell_qty
                    continue
                if status not in ("PLACED", "SUBMITTED"):
                    continue
                if action == "BUY":
                    prev_b = logged_trades.get(sym) or {}
                    legacy_sl = float(o.get("stop_loss", 0) or 0)
                    logged_trades[sym] = {
                        "source": "orders_log.json",
                        "symbol": sym,
                        "broker": o.get("broker", "UNKNOWN"),
                        "product": o.get("product", "MTF"),
                        "entry_price": float(o.get("ltp", 0) or 0),
                        "stop_loss": legacy_sl,  # CURRENT stop (may have been ratcheted)
                        # ORIGINAL stop of the first lot: explicit field on new rows; never the ratcheted value
                        "initial_stop_loss": float(prev_b.get("initial_stop_loss") or 0) or float(o.get("initial_stop_loss", 0) or 0),
                        "initial_source": prev_b.get("initial_source") or "orders_log",
                        "legacy_stop_loss": float(prev_b.get("legacy_stop_loss") or 0) or legacy_sl,
                        "qty": int(o.get("quantity", 0) or 0),
                        "timestamp": o.get("timestamp", ""),
                        "mode": o.get("mode", "MODERATE")
                    }
        except Exception as e:
            print(f"Notice reading orders_log.json: {e}")

    # 2. Check active Journal.xlsx
    for x_path in [SCRIPT_DIR / "Journal.xlsx"]:
        if not x_path.is_file():
            continue
        try:
            import openpyxl
            wb = openpyxl.load_workbook(x_path, data_only=True)
            if "Trade Journal" in wb.sheetnames:
                ws = wb["Trade Journal"]
                for r in list(ws.iter_rows(values_only=True))[1:]:
                    if not r or len(r) < 11:
                        continue
                    sym = str(r[2] or "").strip().upper()
                    status = str(r[10] or "").upper()
                    exit_p = r[8]
                    if sym and "CLOSED" not in status and (exit_p is None or exit_p == 0 or exit_p == ""):
                        entry_p = float(r[4] or 0)
                        sl_p = float(r[5] or 0)
                        target_p = float(r[6] or 0)
                        qty = int(float(r[7] or 0))
                        prev_j = logged_trades.get(sym) or {}
                        j_explicit = float(prev_j.get("initial_stop_loss") or 0)
                        _c22 = str(r[21] if len(r) > 21 else "").upper()
                        logged_trades[sym] = {
                            "source": x_path.name,
                            "symbol": sym,
                            "broker": "JOURNAL",
                            # the broker the trade really sits at (Journal col 22 note); "broker" above is just a source tag
                            "journal_broker": ("zerodha" if "ZERODHA" in _c22 else "dhan" if "DHAN" in _c22
                                               else "upstox" if "UPSTOX" in _c22 else ""),
                            "product": "SWING",
                            "entry_price": entry_p,
                            "stop_loss": sl_p,
                            # Journal stop = original stop (server source of truth); beats legacy (possibly ratcheted) log stops
                            "initial_stop_loss": j_explicit if j_explicit > 0 else sl_p,
                            "initial_source": prev_j.get("initial_source") if j_explicit > 0 else "journal",
                            "legacy_stop_loss": prev_j.get("legacy_stop_loss", 0),
                            "target": target_p,
                            "qty": qty,
                            "date": str(r[1] or ""),
                            "status": status
                        }
        except Exception:
            pass

    # 3. Check tracked_holdings.json
    tracked_file = SCRIPT_DIR / "tracked_holdings.json"
    if tracked_file.is_file():
        try:
            with open(tracked_file, "r", encoding="utf-8") as f:
                th_data = json.load(f)
            for sym, meta in th_data.items():
                sym_u = sym.strip().upper()
                if sym_u not in logged_trades:
                    logged_trades[sym_u] = {
                        "source": "tracked_holdings.json",
                        "symbol": sym_u,
                        "broker": meta.get("broker", "UNKNOWN"),
                        "product": "CNC",
                        "stop_loss": float(meta.get("sl", 0) or 0),
                        "target": float(meta.get("target", 0) or 0),
                        "notes": meta.get("notes", "")
                    }
                else:
                    th_sl = float(meta.get("sl", 0) or 0)
                    if th_sl > 0:
                        curr_sl = float(logged_trades[sym_u].get("stop_loss", 0) or 0)
                        # Active trailed SL in tracked_holdings takes precedence if tighter
                        if curr_sl == 0 or th_sl > curr_sl:
                            logged_trades[sym_u]["stop_loss"] = th_sl
                    if not logged_trades[sym_u].get("target") and meta.get("target"):
                        logged_trades[sym_u]["target"] = float(meta["target"])
        except Exception:
            pass

    # 4. Filter out any ignored/blacklisted symbols
    try:
        cfg = load_config()
        ignored_symbols = set(s.upper() for s in cfg.get("ignored_symbols", ["MOTHERSON"]))
        for ig in ignored_symbols:
            logged_trades.pop(ig, None)
    except Exception:
        pass

    # 5. Trades we already recorded an exit for are not open, even while the Journal row is still OPEN
    #    (sync_journal only runs 09:14 / 15:35 / 15:45 on weekdays) — so a stop hit at 09:16 no longer lingers all day.
    try:
        _marks = load_exit_markers()
        if _marks:
            for _s in list(logged_trades.keys()):
                _d = str(logged_trades[_s].get("date") or "")[:10] or None
                if is_exit_marked(_s, entry_date=_d, _markers=_marks):
                    logged_trades.pop(_s, None)
    except Exception:
        pass

    return logged_trades


_DAILY_EMA_ATR_CACHE = {}  # (symbol, date_str) -> dict

# Peak-based trailing rules (A: 30% give-back cap, B: parabolic 5 EMA, C: Day-1 spurt shield) may only tighten the
# exchange-resident stop to within this many DAILY ATRs of the current/last price. The stop that must survive the
# open is therefore never inside the stock's normal daily noise (staged locks: breakeven / +1R / +2R are unaffected).
PEAK_RULE_ATR_FLOOR_MULT = 1.0
PEAK_RULE_FALLBACK_ATR_PCT = 2.5  # % of price used as ATR when ATR14 is unavailable

# The staged profit-lock rungs (breakeven @1.5R, +1R @2R, +2R/10EMA @3R) are ATR-floored too. Initial stops are
# ~0.5 ATR wide (median 1.5% vs a 3.4% daily ATR), so a rung measured in R sits INSIDE one day's normal range:
# on 23 Nov the +2R rung put MILKYMIST's stop 1.5% under a 4%-ATR stock and the opening dip sold it at 319 (it closed
# 339). With the floor a rung can only tighten the stop to within STAGED floor distance of price. Config key
# `staged_rung_atr_floor` (bool) switches it off.
STAGED_RUNG_ATR_FLOOR = True

# Minimum improvement for a stop to be moved. Stops are whole rupees, so the old test `target > curr + 1.0` really
# demanded a Rs2 step (4.4% on a Rs45 stock) and blocked valid moves. Now: max(Rs1, 0.1% of the current stop).
RATCHET_MIN_STEP_PCT = 0.1


def atr_floor_stop(ltp, atr14=None):
    """Highest stop allowed for a tightening move: price - PEAK_RULE_ATR_FLOOR_MULT x daily ATR14 (fallback % of price)."""
    try:
        ltp = float(ltp or 0.0)
        if ltp <= 0:
            return 0
        a = float(atr14) if (atr14 and float(atr14) > 0) else ltp * PEAK_RULE_FALLBACK_ATR_PCT / 100.0
        return round_to_clean_int(ltp - PEAK_RULE_ATR_FLOOR_MULT * a)
    except Exception:
        return 0


def ratchet_min_step(curr_sl):
    """Smallest worthwhile stop move in rupees (never below one whole rupee: stops are whole numbers)."""
    try:
        return max(1, int(math.ceil(float(curr_sl or 0.0) * RATCHET_MIN_STEP_PCT / 100.0)))
    except Exception:
        return 1


def floor_staged_target(target, current_sl, ltp, atr14=None, enabled=True):
    """
    Applies the ATR floor to a staged-rung target. Returns (target, was_floored). The result never goes below the
    current stop (stops only ratchet up) and is untouched when the rung would not tighten the stop anyway.
    """
    try:
        target = float(target or 0.0); current_sl = float(current_sl or 0.0)
    except Exception:
        return target, False
    if not enabled or target <= current_sl:
        return target, False
    fl = atr_floor_stop(ltp, atr14)
    if fl <= 0 or target <= fl:
        return target, False
    return max(current_sl, float(fl)), True


def peak_sampling_allowed():
    """Peak (highest_ltp) is only sampled from 09:30 IST so opening-minute spikes never define the give-back peak."""
    now = get_ist_now()
    if now.weekday() >= 5:
        return False
    mins = now.hour * 60 + now.minute
    return (9 * 60 + 30) <= mins <= (15 * 60 + 30)


def resolve_initial_stop(log_meta, th_entry):
    """
    Resolves the ORIGINAL (1R) stop of a position. Returns (initial_sl, source, lockable).
    Priority: locked tracked value > explicit initial stop (orders_log BUY row / Journal.xlsx) >
    legacy orders_log stop (may be a ratcheted value on old rows) > none (caller falls back to a structural guess).
    The ratcheted/current stop is NEVER used as the R base.
    """
    th_entry = th_entry or {}
    log_meta = log_meta or {}
    th_ini = float(th_entry.get("initial_sl") or 0.0)
    if th_entry.get("initial_sl_locked") and th_ini > 0:
        return th_ini, "locked", False
    ini = float(log_meta.get("initial_stop_loss") or 0.0)
    if ini > 0:
        return ini, str(log_meta.get("initial_source") or "orders_log"), True
    legacy = float(log_meta.get("legacy_stop_loss") or 0.0)
    if legacy > 0:
        return legacy, "legacy_orders_log", True
    return 0.0, "none", False


def lots_risk_per_share(th_entry):
    """Quantity-weighted risk per share across lots (R per lot). Returns None if no usable lots."""
    lots = (th_entry or {}).get("lots") or []
    tot_q = 0.0
    tot_risk = 0.0
    for lot in lots:
        try:
            q = float(lot.get("qty") or 0)
            risk = float(lot.get("entry_price") or 0) - float(lot.get("initial_sl") or 0)
        except Exception:
            continue
        if q > 0 and risk > 0:
            tot_q += q
            tot_risk += q * risk
    return (tot_risk / tot_q) if tot_q > 0 else None


def get_daily_emas_and_atr(symbol, token=None):
    """
    Fetches daily candle history from Upstox and computes:
    - 10 EMA (Jeff Sun short-term momentum trailing guide)
    - 20 EMA (Secondary trend baseline)
    - 50 SMA (Institutional structural trend)
    - ATR 14 (Average True Range daily volatility)
    """
    sym = (symbol or "").strip().upper()
    today_iso = datetime.now().strftime("%Y-%m-%d")
    cache_key = (sym, today_iso)
    if cache_key in _DAILY_EMA_ATR_CACHE:
        return _DAILY_EMA_ATR_CACHE[cache_key]

    res = {
        "ema5": None,
        "ema10": None,
        "ema20": None,
        "sma50": None,
        "atr14": None,
        "prev_day_low": None,
        "prev_day_close": None
    }

    try:
        if not token:
            cfg = load_config()
            token = cfg.get("upstox", {}).get("access_token", "").strip()
        if not token:
            return res

        from upstox_tablet_scanner import get_instrument_key
        inst_key = get_instrument_key(sym)
        if not inst_key or not (inst_key.startswith("NSE_EQ|") or inst_key.startswith("NSE_INDEX|")):
            return res

        encoded = urllib.parse.quote(inst_key)
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0"
        }
        from_str = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
        url = f"https://api.upstox.com/v2/historical-candle/{encoded}/day/{today_iso}/{from_str}"

        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=4) as resp:
            d = json.loads(resp.read().decode("utf-8"))

        raw_candles = d.get("data", {}).get("candles", [])
        if raw_candles:
            chronological = list(reversed(raw_candles))
            closes = [float(c[4]) for c in chronological]

            def _calc_ema(vals, period):
                if not vals:
                    return None
                if len(vals) < period:
                    return vals[-1]
                k = 2.0 / (period + 1.0)
                e = sum(vals[:period]) / period
                for v in vals[period:]:
                    e = (v * k) + (e * (1.0 - k))
                return e

            ema5 = _calc_ema(closes, 5)
            ema10 = _calc_ema(closes, 10)
            ema20 = _calc_ema(closes, 20)
            sma50 = sum(closes[-50:]) / min(len(closes), 50) if closes else None

            trs = []
            for i in range(1, len(chronological)):
                h = float(chronological[i][2])
                l = float(chronological[i][3])
                pc = float(chronological[i-1][4])
                tr = max(h - l, abs(h - pc), abs(l - pc))
                trs.append(tr)
            atr14 = sum(trs[-14:]) / min(len(trs), 14) if trs else None

            res["ema5"] = round(ema5, 2) if ema5 is not None else None
            res["ema10"] = round(ema10, 2) if ema10 is not None else None
            res["ema20"] = round(ema20, 2) if ema20 is not None else None
            res["sma50"] = round(sma50, 2) if sma50 is not None else None
            res["atr14"] = round(atr14, 2) if atr14 is not None else None
            res["prev_day_low"] = float(chronological[-2][3]) if len(chronological) >= 2 else (float(chronological[-1][3]) if chronological else None)
            res["prev_day_close"] = float(chronological[-2][4]) if len(chronological) >= 2 else (float(chronological[-1][4]) if chronological else None)

            _DAILY_EMA_ATR_CACHE[cache_key] = res
    except Exception:
        pass

    return res


def ratchet_broker_stop_loss(broker, symbol, quantity, new_sl_price, entry_price=None, product="MTF", instrument_key=None, exchange=None, ltp=None, rule=None):
    """
    P3 Multi-Stage Trailing Stop-Loss Ratchet Engine:
    Ratchets the Stop-Loss up to new_sl_price on the live broker (Upstox, Dhan, Zerodha).
    Supports:
    - Stage 1: -0.5R (Cut risk 50%)
    - Stage 2: Breakeven (+0.15% fee buffer)
    - Stage 3: +1.0R (Lock in guaranteed 1R gain)
    - Stage 4: +2.0R / 10 EMA (Ride the trend)
    Atomically modifies existing GTT trigger or regular exchange stop-loss order.
    """
    sym = (symbol or "").strip().upper()
    b = (broker or "").strip().lower()

    target_sl = round_to_clean_int(new_sl_price)
    target_exchange = resolve_symbol_exchange(sym, exchange)

    # Pre-Flight Guard: Exchange Rule Trigger Price < LTP for Sell orders
    q, _ = fetch_live_quote(sym)
    current_ltp = float(q.get("ltp", 0) or 0) if q else float(ltp or 0)
    if current_ltp > 0 and current_ltp <= target_sl:
        return False, {
            "status": "failed",
            "message": f"Cannot ratchet {sym} to ₹{target_sl:,.0f}: Current LTP (₹{current_ltp:,.2f}) is at or below target SL. Exchange rules require Trigger Price < LTP for Sell Stop-Loss orders.",
            "target_sl": target_sl,
            "current_ltp": current_ltp
        }

    # Step 1: Query live pending SL order on broker (GTT or regular)
    try:
        existing_sl = get_pending_stop_loss_order(sym, broker=b, strict=True)
    except GttLookupError as e:
        return False, {
            "status": "failed",
            "message": f"Could not read existing {b} stop orders ({e}); ratchet skipped so no duplicate stop is created.",
            "target_sl": target_sl
        }
    ok = False
    res = None
    atomic_success = False

    if existing_sl:
        old_oid = existing_sl["order_id"]
        is_gtt = existing_sl.get("is_gtt", False)
        old_trig = float(existing_sl.get("trigger_price") or 0)
        old_qty = int(existing_sl.get("quantity") or 0)
        if old_trig >= target_sl:
            ok = True
            atomic_success = True
            res = {"status": "success", "mode": "ALREADY_AT_OR_ABOVE_TARGET", "order_id": old_oid, "sl_price": old_trig}
            # Higher stop already in place, but it may cover fewer shares than we now hold (pyramid add): widen it,
            # keeping the higher trigger.
            if is_gtt and int(quantity) > old_qty > 0:
                w_ok, w_res = modify_broker_gtt_stop_loss(
                    broker=b, order_id=old_oid, quantity=quantity, new_sl_price=old_trig, symbol=sym,
                    transaction_type="SELL", exchange=existing_sl.get("exchange") or target_exchange,
                    product=existing_sl.get("product") or product
                )
                if w_ok:
                    res = {"status": "success", "mode": "ALREADY_AT_OR_ABOVE_TARGET", "order_id": str(w_res or old_oid),
                           "sl_price": old_trig, "widened_qty": int(quantity)}
                else:
                    ok = False
                    atomic_success = False
                    res = {"status": "failed", "mode": "WIDEN_FAILED", "order_id": None, "sl_price": old_trig,
                           "error": f"stop covers {old_qty} of {int(quantity)} shares; widen failed: {w_res}"}
        elif is_gtt:
            # Atomically modify existing permanent GTT trigger directly
            gtt_ex = existing_sl.get("exchange") or target_exchange
            gtt_prod = existing_sl.get("product") or product
            mod_ok, mod_res = modify_broker_gtt_stop_loss(
                broker=b,
                order_id=old_oid,
                quantity=quantity,
                new_sl_price=target_sl,
                symbol=sym,
                transaction_type="SELL",
                exchange=gtt_ex,
                product=gtt_prod
            )
            if mod_ok:
                ok = True
                atomic_success = True
                new_oid = str(mod_res) if mod_res else old_oid
                res = {"status": "success", "mode": "ATOMIC_GTT_MODIFY", "order_id": new_oid, "sl_price": target_sl}
        else:
            # Modify regular exchange order
            mod_ok, mod_res = modify_broker_stop_loss(b, old_oid, quantity, target_sl, transaction_type="SELL")
            if mod_ok:
                ok = True
                atomic_success = True
                res = {"status": "success", "mode": "ATOMIC_MODIFY", "order_id": old_oid, "sl_price": target_sl}
            else:
                cancel_broker_order(b, old_oid)
                time.sleep(0.6)

    if not ok and not (isinstance(res, dict) and res.get("mode") == "WIDEN_FAILED"):
        # Step 2: Fresh GTT placement if no GTT trigger existed or modify failed
        place_ok, place_res = place_broker_gtt_stop_loss(
            broker=b,
            symbol=sym,
            quantity=quantity,
            sl_price=target_sl,
            instrument_key=instrument_key,
            product=product,
            transaction_type="SELL",
            exchange=target_exchange
        )
        if not place_ok:
            # Fall back to regular DAY stop-loss order if GTT placement is rejected
            place_ok, place_res = place_broker_stop_loss(
                broker=b,
                symbol=sym,
                quantity=quantity,
                sl_price=target_sl,
                instrument_key=instrument_key,
                product=product,
                transaction_type="SELL"
            )
        ok = place_ok
        res = {"status": "success" if place_ok else "failed", "mode": "GTT_PLACE", "order_id": place_res if place_ok else None, "error": place_res if not place_ok else None, "sl_price": target_sl}

    # One stop per position: remove any extra stop triggers left behind by earlier mismatches/retries
    if ok and existing_sl and existing_sl.get("is_gtt"):
        try:
            removed = cancel_duplicate_gtts(existing_sl)
            if removed:
                print(f"🧹 Cancelled {len(removed)} duplicate stop order(s) for {sym}: {removed}")
        except Exception as _dup_err:
            print(f"Notice cancelling duplicate stops for {sym}: {_dup_err}")

    # The stop that is ACTUALLY live at the broker after this call (never lower than an existing higher trigger)
    effective_sl = target_sl
    if isinstance(res, dict) and res.get("mode") == "ALREADY_AT_OR_ABOVE_TARGET":
        effective_sl = round_to_clean_int(res.get("sl_price") or target_sl)

    # Step 3: Update orders_log.json (ONLY when the broker really holds the stop — a failed ratchet must not
    # make the log claim a protection level that does not exist)
    try:
        log_f = SCRIPT_DIR / "orders_log.json"
        if ok and log_f.is_file():
            with open(log_f, "r", encoding="utf-8") as f:
                logs = json.load(f)
            updated = False
            # Update the open BUY row (not a trailing REARMED/EXIT bookkeeping row) and PRESERVE the original stop
            # in "initial_stop_loss" before overwriting the current stop — the ratchet must never erase the R base.
            def _is_open_buy(e):
                return (str(e.get("symbol", "")).upper() == sym and str(e.get("action", "")).upper() == "BUY"
                        and str(e.get("status", "")).upper() in ("PLACED", "SUBMITTED"))
            entry = next((e for e in reversed(logs) if _is_open_buy(e)), None) \
                or next((e for e in reversed(logs) if str(e.get("symbol", "")).upper() == sym), None)
            if entry is not None:
                if not entry.get("initial_stop_loss"):
                    entry["initial_stop_loss"] = entry.get("stop_loss")
                entry["stop_loss"] = effective_sl
                entry["ratcheted_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                if ok:
                    oid = res.get("order_id") if isinstance(res, dict) else str(res)
                    if oid:
                        entry["sl_order_id"] = oid
                        entry["sl_status"] = "PENDING"
                updated = True
            if updated:
                atomic_write_json(log_f, logs)
    except Exception as e:
        print(f"Notice updating orders_log: {e}")

    # Step 4: Update tracked_holdings.json if position is tracked
    if ok:
        try:
            th_f = SCRIPT_DIR / "tracked_holdings.json"
            if th_f.is_file():
                with open(th_f, "r", encoding="utf-8") as f:
                    th = json.load(f)
                if sym in th:
                    _prev_sl = float(th[sym].get("sl") or 0.0)
                    th[sym]["sl"] = effective_sl
                    # Stop history for the trade log: WHEN the stop moved, from/to, which rule asked, price at the time.
                    # (Added after 23 Nov: nothing recorded which rung/rule set the stop that finally got hit.)
                    try:
                        if abs(effective_sl - _prev_sl) > 1e-9:
                            _hist = list(th[sym].get("stop_history") or [])
                            _hist.append({
                                "t": get_ist_now().strftime("%Y-%m-%d %H:%M:%S"),
                                "from": round(_prev_sl, 2), "to": round(float(effective_sl), 2),
                                "rule": str(rule or th[sym].get("last_trail_rule") or "unspecified")[:60],
                                "ltp": round(float(current_ltp or ltp or 0.0), 2),
                                "mode": "modify" if atomic_success else "fresh"
                            })
                            th[sym]["stop_history"] = _hist[-30:]
                            th[sym]["last_stop_rule"] = _hist[-1]["rule"]
                    except Exception:
                        pass
                    mode_str = "Atomic Modify" if atomic_success else "Fresh SL"
                    oid_str = res.get("order_id", "N/A") if isinstance(res, dict) else str(res)
                    th[sym]["notes"] = f"{th[sym].get('broker', b.upper())} Holding | Trailed to ₹{effective_sl} ({mode_str} {oid_str})"
                    atomic_write_json(th_f, th)
        except Exception as e:
            print(f"Notice updating tracked_holdings: {e}")

    return ok, {
        "status": "success" if ok else "failed",
        "symbol": sym,
        "entry_price": entry_price,
        "target_sl": target_sl,
        "sl_price": effective_sl if ok else target_sl,
        "effective_sl": effective_sl if ok else None,
        "breakeven_sl": target_sl,
        "broker": broker,
        "mode": "ATOMIC_MODIFY" if atomic_success else "FRESH_PLACE",
        "details": res
    }


def ratchet_stop_loss_to_breakeven(broker, symbol, quantity, entry_price, product="MTF", instrument_key=None, exchange=None, ltp=None, rule="BREAKEVEN (+0.15%)"):
    """
    Ratchets Stop-Loss up to Breakeven (+0.15% fee buffer) on the live broker.
    Wraps ratchet_broker_stop_loss.
    """
    raw_be = entry_price * 1.0015
    breakeven_sl = round_to_clean_int(raw_be)
    return ratchet_broker_stop_loss(
        broker=broker,
        symbol=symbol,
        quantity=quantity,
        new_sl_price=breakeven_sl,
        entry_price=entry_price,
        product=product,
        instrument_key=instrument_key,
        exchange=exchange,
        ltp=ltp,
        rule=rule
    )


def rearm_overnight_stop_losses(notify=True, force=False):
    """
    P0 GTT Permanent Stop-Loss Protection Engine:
    Reconciles all open positional trades against permanent 1-year GTT triggers
    (Zerodha GTT, Dhan Forever Orders, Upstox v3 GTT).
    GTT orders do NOT expire at 15:30 IST and remain active 24/7/365.
    If any open position lacks an active GTT order, automatically submits
    a fresh GTT Stop-Loss directly to the broker (can be done anytime, even when market is closed!).
    Eliminates frantic pre-market and market-open order placement activity!

    If market is closed and force=False, performs an audit report without submitting live orders
    (since Indian exchanges reject STOP_LOSS orders as AMO).
    Sends formatted notification card to Telegram Topics 'orders' and 'risk_trailing'.
    """
    # Scheduled runs (cron 09:15, scanner 15:20: notify=True, not forced) do nothing on exchange holidays/weekends:
    # prices are stale, there is nothing to protect that was not protected at the last close, and each run posted a
    # report. Manual /gtt (notify=False) and forced runs still execute.
    if notify and not force and not is_trading_day():
        print(f"ℹ️ Rearm skipped: {get_ist_now().strftime('%Y-%m-%d')} is not an NSE trading day.")
        return {"status": "skipped", "reason": "non-trading day", "market_open": False, "rearmed": [], "trailed_up": [],
                "audit_only": [], "already_protected": [], "critical_alerts": [], "failed": [],
                "report_text": "ℹ️ Rearm skipped: not an NSE trading day."}

    market_open = is_market_open()
    all_pos, totals, broker_status = fetch_all_positions()

    tracked_holdings = {}
    try:
        th_f = SCRIPT_DIR / "tracked_holdings.json"
        if th_f.is_file():
            with open(th_f, "r", encoding="utf-8") as f:
                tracked_holdings = json.load(f)
    except Exception:
        pass

    orders_log = []
    try:
        ol_f = SCRIPT_DIR / "orders_log.json"
        if ol_f.is_file():
            with open(ol_f, "r", encoding="utf-8") as f:
                orders_log = json.load(f)
    except Exception:
        pass

    rearmed = []
    already_protected = []
    trailed_up = []
    critical_alerts = []
    failed = []
    audit_only = []

    now_str = get_ist_now().strftime("%d %b %Y, %H:%M:%S IST")

    # Fetch dynamic trailing recommendations from trailing engine
    trailing_recommendations = {}
    trailing_rules = {}
    try:
        enriched_pos = get_all_open_positions_with_trailing_sl()
        for ep in enriched_pos:
            ep_sym = str(ep.get("symbol", "")).upper()
            ep_rec = float(ep.get("recommended_sl", 0.0) or 0.0)
            if ep_sym and ep_rec > 0:
                trailing_recommendations[ep_sym] = ep_rec
                trailing_rules[ep_sym] = str(ep.get("action_badge") or "Trailing Engine")
    except Exception as e:
        print(f"Notice fetching trailing recommendations for rearm: {e}")

    cfg_rearm = load_config()
    ignored_symbols_rearm = set(s.upper() for s in cfg_rearm.get("ignored_symbols", ["MOTHERSON"]))

    # Cancel stop orders left behind for shares that are no longer held (see sweep_orphan_stops for the safeguards)
    orphan_sweep = []
    if cfg_rearm.get("auto_cancel_orphan_stops", True):
        try:
            orphan_sweep = sweep_orphan_stops()
        except Exception as e:
            print(f"Notice orphan-stop sweep: {e}")

    unverified = []      # positions whose existing stops could not be read (skipped, so they must be listed)
    ignored_held = []    # held positions skipped because they are in config ignored_symbols
    for p in all_pos:
        sym = p["symbol"].upper()
        if sym in ignored_symbols_rearm:
            if int(p.get("qty", 0) or 0) != 0:
                ignored_held.append(sym)
            continue
        broker = p.get("broker", "DHAN").upper()
        qty = int(p.get("qty", 0))
        if qty == 0:
            continue
        is_short = qty < 0
        abs_qty = abs(qty)
        avg_p = float(p.get("avg_price", 0) or 0)
        ltp = float(p.get("ltp", avg_p) or avg_p)
        prod = p.get("product", "CNC" if broker == "ZERODHA" else "MTF")
        tx_type = "SELL" if not is_short else "BUY"

        # Determine target SL from trailing engine, tracked holdings, or log
        target_sl = 0.0
        source_desc = "Structural"
        if sym in trailing_recommendations and trailing_recommendations[sym] > 0:
            target_sl = trailing_recommendations[sym]
            source_desc = "Trailing Engine"
        elif sym in tracked_holdings and tracked_holdings[sym].get("sl"):
            target_sl = float(tracked_holdings[sym]["sl"])
            source_desc = "Tracked Holdings"
        if target_sl <= 0:
            for o in reversed(orders_log):
                if o.get("symbol", "").upper() == sym and float(o.get("stop_loss", 0) or 0) > 0:
                    target_sl = float(o["stop_loss"])
                    source_desc = "Orders Log"
                    break
        if target_sl <= 0 and avg_p > 0:
            if is_short:
                target_sl = round_to_clean_int(avg_p * 1.025)
            else:
                target_sl = round_to_clean_int(avg_p * 0.975)
            source_desc = "Default 2.5% SL"

        target_sl = round_to_clean_int(target_sl)

        # Pre-flight exchange rule validation against current LTP:
        if not is_short and ltp > 0 and ltp <= target_sl:
            critical_alerts.append({
                "symbol": sym,
                "broker": broker,
                "qty": abs_qty,
                "ltp": ltp,
                "target_sl": target_sl,
                "reason": f"LTP (₹{ltp:,.2f}) <= SL Trigger (₹{target_sl:,.2f}). Position is underwater past Stop-Loss!"
            })
            continue
        elif is_short and ltp > 0 and ltp >= target_sl:
            critical_alerts.append({
                "symbol": sym,
                "broker": broker,
                "qty": abs_qty,
                "ltp": ltp,
                "target_sl": target_sl,
                "reason": f"LTP (₹{ltp:,.2f}) >= SL Trigger (₹{target_sl:,.2f}). Short position is underwater past Stop-Loss!"
            })
            continue

        # Check if already has an active pending Stop-Loss order on broker
        try:
            pending_sl = get_pending_stop_loss_order(sym, broker=broker, strict=True)
        except GttLookupError as _lk:
            print(f"⚠️ Rearm skipped for {sym} ({broker}): cannot read existing stops ({_lk}) — not risking a duplicate")
            unverified.append({"symbol": sym, "broker": broker, "qty": abs_qty, "target_sl": target_sl,
                               "error": str(_lk)[:160]})
            continue
        if pending_sl:
            # Housekeeping: one stop per position, sized to what is actually held (shrink an oversized stop that
            # would SELL shares we no longer own; widen an undersized one).
            try:
                if pending_sl.get("is_gtt"):
                    cancel_duplicate_gtts(pending_sl)
                    if not is_short and int(pending_sl.get("quantity") or 0) != int(abs_qty):
                        qty_changed, qty_msg = ensure_stop_quantity(pending_sl, abs_qty, product=prod, symbol=sym)
                        if qty_changed:
                            print(f"🔧 Resized {sym} stop {pending_sl.get('quantity')} -> {abs_qty} shs ({qty_msg})")
                            pending_sl["quantity"] = int(abs_qty)
            except Exception as _hk:
                print(f"Notice stop housekeeping for {sym}: {_hk}")
            curr_sl = float(pending_sl.get("trigger_price", 0.0) or 0.0)
            # If target trailing SL has advanced higher than active broker SL, automatically ratchet and modify!
            _step = ratchet_min_step(curr_sl)   # whole-rupee stops: max(Rs1, 0.1%) instead of the old ">curr+1.0" (= Rs2)
            if (not is_short and target_sl - curr_sl >= _step) or (is_short and curr_sl - target_sl >= _step):
                ratchet_ok, r_res = ratchet_broker_stop_loss(
                    broker=broker,
                    symbol=sym,
                    quantity=abs_qty,
                    new_sl_price=target_sl,
                    entry_price=avg_p,
                    product=prod,
                    ltp=ltp,
                    rule=f"REARM {trailing_rules.get(sym, source_desc)}"
                )
                if ratchet_ok:
                    trailed_up.append({
                        "symbol": sym,
                        "broker": broker,
                        "qty": abs_qty,
                        "old_sl": curr_sl,
                        "new_sl": target_sl,
                        "order_id": pending_sl.get("order_id", "N/A"),
                        "source": source_desc
                    })
                    try:
                        th_f = SCRIPT_DIR / "tracked_holdings.json"
                        if th_f.is_file():
                            with open(th_f, "r", encoding="utf-8") as f:
                                th_data = json.load(f)
                        else:
                            th_data = {}
                        if sym not in th_data:
                            th_data[sym] = {"broker": broker}
                        th_data[sym]["sl"] = target_sl
                        th_data[sym]["notes"] = f"{broker} Holding | Trailed GTT Stop (SL: ₹{target_sl:,.0f})"
                        atomic_write_json(th_f, th_data)
                    except Exception:
                        pass
                    continue
                else:
                    # The trail did NOT reach the broker. The old stop is still live, but this is a failure, not a "tick".
                    r_msg = ""
                    if isinstance(r_res, dict):
                        r_msg = str((r_res.get("details") or {}).get("error") or r_res.get("message") or "")[:160]
                    failed.append({
                        "symbol": sym,
                        "broker": broker,
                        "qty": abs_qty,
                        "error": f"Trail to ₹{target_sl:,.0f} FAILED — old stop ₹{curr_sl:,.0f} still active. {r_msg}".strip()
                    })
                    continue
            else:
                already_protected.append({
                    "symbol": sym,
                    "broker": broker,
                    "qty": pending_sl.get("quantity", abs_qty),
                    "sl": curr_sl,
                    "order_id": pending_sl.get("order_id", "N/A"),
                    "status": pending_sl.get("status", "PENDING"),
                    "is_gtt": bool(pending_sl.get("is_gtt"))
                })
                continue

        # GTT Advantage: GTT/Forever orders can be submitted 24/7 even when market is closed!
        # Place fresh GTT Stop-Loss directly on broker (valid for 1 year)
        ok, res = place_broker_gtt_stop_loss(
            broker=broker,
            symbol=sym,
            quantity=abs_qty,
            sl_price=target_sl,
            product=prod,
            transaction_type=tx_type
        )
        day_only = False
        gtt_err = str(res)[:120] if not ok else ""
        if not ok and market_open:
            # Fallback to regular SL order only during market hours
            ok, res = place_broker_stop_loss(
                broker=broker,
                symbol=sym,
                quantity=abs_qty,
                sl_price=target_sl,
                product=prod,
                transaction_type=tx_type
            )
            day_only = bool(ok)

        if ok:
            new_oid = str(res)
            rearmed.append({
                "symbol": sym,
                "broker": broker,
                "qty": abs_qty,
                "sl": target_sl,
                "order_id": new_oid,
                "source": source_desc + (" — DAY ORDER ONLY" if day_only else "")
            })
            if day_only:
                # A day stop lapses at 15:30: the position would be naked overnight although the report looks fine.
                critical_alerts.append({
                    "symbol": sym,
                    "broker": broker,
                    "qty": abs_qty,
                    "ltp": ltp,
                    "target_sl": target_sl,
                    "reason": (f"Permanent GTT rejected ({gtt_err}); only a DAY stop @ ₹{target_sl:,.0f} was placed — "
                               f"it EXPIRES at 15:30 and the position will be UNPROTECTED overnight. Place a GTT manually or re-run /rearm.")
                })
            # Update orders_log.json
            try:
                ol_f = SCRIPT_DIR / "orders_log.json"
                if ol_f.is_file():
                    with open(ol_f, "r", encoding="utf-8") as f:
                        logs = json.load(f)
                else:
                    logs = []
                logs.append({
                    "timestamp": get_ist_now().strftime("%Y-%m-%d %H:%M:%S IST"),
                    "symbol": sym,
                    "broker": broker,
                    "product": prod,
                    "action": tx_type,
                    "quantity": abs_qty,
                    "ltp": ltp,
                    "exposure": round(abs_qty * ltp, 2),
                    "stop_loss": target_sl,
                    "sl_order_id": new_oid,
                    "sl_status": "PENDING",
                    "status": "REARMED",
                    "notes": f"Overnight Auto-Rearm ({source_desc})"
                })
                atomic_write_json(ol_f, logs)
            except Exception as e:
                print(f"Notice updating orders_log on rearm: {e}")

            # Update tracked_holdings.json
            try:
                th_f = SCRIPT_DIR / "tracked_holdings.json"
                if th_f.is_file():
                    with open(th_f, "r", encoding="utf-8") as f:
                        th_data = json.load(f)
                else:
                    th_data = {}
                if sym not in th_data:
                    th_data[sym] = {"broker": broker}
                th_data[sym]["sl"] = target_sl
                th_data[sym]["notes"] = f"{broker} Holding | Rearmed Overnight SL (Order {new_oid})"
                atomic_write_json(th_f, th_data)
            except Exception as e:
                print(f"Notice updating tracked_holdings on rearm: {e}")
        else:
            failed.append({
                "symbol": sym,
                "broker": broker,
                "qty": abs_qty,
                "target_sl": target_sl,
                "error": str(res)
            })

    # Build report card. Compact layout, same facts: every position keeps symbol, broker, qty, stop, order id and
    # source. The verdict ("X/Y protected") comes first; nothing is silently left out (unverified + ignored are listed).
    tot_protected = len(rearmed) + len(already_protected) + len(trailed_up)
    tot_checked = tot_protected + len(critical_alerts) + len(failed) + len(unverified) + len(audit_only) \
        - len([r for r in rearmed if "DAY ORDER ONLY" in str(r.get("source", ""))])   # day-only stops are also a critical alert
    verdict_icon = "✅" if tot_protected >= tot_checked and not failed and not unverified and not critical_alerts else "⚠️"
    lines = [
        f"🛡️ <b>STOP-LOSS AUDIT</b> — <i>{now_str}</i>",
        f"{verdict_icon} <b>{tot_protected}/{tot_checked} positions protected</b>",
        "<i>Permanent GTT / Forever stops: active 24/7 at the broker, no 15:30 expiry.</i>",
        "━━━━━━━━━━━━━━━━━━━━━━",
    ]

    def _oid(x):
        return f"<code>{_h(x)}</code>"

    def _h(s):
        # free text (reasons/errors) can contain '<' (e.g. "LTP <= SL"), which breaks Telegram HTML parsing
        return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    if trailed_up:
        lines.append(f"📈 <b>Trailed up ({len(trailed_up)})</b>")
        for tu in trailed_up:
            lines.append(f"• <b>{tu['symbol']}</b> ₹{tu['old_sl']:,.0f} → <b>₹{tu['new_sl']:,.0f}</b> · {tu['qty']} sh · {tu['broker']}")
            lines.append(f"   <i>{_h(tu['source'])}</i> · GTT {_oid(tu['order_id'])}")
        lines.append("")

    if rearmed:
        lines.append(f"🔄 <b>New stops placed ({len(rearmed)})</b>")
        for r in rearmed:
            lines.append(f"• <b>{r['symbol']}</b> ₹{r['sl']:,.2f} · {r['qty']} sh · {r['broker']}")
            lines.append(f"   <i>{_h(r['source'])}</i> · ID {_oid(r['order_id'])}")
        lines.append("")

    if already_protected:
        lines.append(f"✅ <b>Already protected ({len(already_protected)})</b>")
        for ap in already_protected:
            kind = "GTT" if ap.get("is_gtt", True) else "⚠️ DAY stop (expires 15:30)"
            lines.append(f"• <b>{ap['symbol']}</b> ₹{ap['sl']:,.2f} · {ap['qty']} sh · {ap['broker']} · {kind} {_oid(ap['order_id'])}")
        lines.append("")

    if critical_alerts:
        lines.append(f"🚨 <b>CRITICAL — underwater / unprotected ({len(critical_alerts)})</b>")
        for ca in critical_alerts:
            lines.append(f"• <b>{ca['symbol']}</b> ({ca['broker']}): {_h(ca['reason'])}")
        lines.append("")

    if failed:
        lines.append(f"❌ <b>Failed ({len(failed)})</b>")
        for fld in failed:
            lines.append(f"• <b>{fld['symbol']}</b> ({fld['broker']}, {fld.get('qty', '?')} sh): {_h(fld['error'])}")
        lines.append("")

    if unverified:
        lines.append(f"❔ <b>Could not verify ({len(unverified)})</b> — broker stop list unreadable, nothing changed")
        for uv in unverified:
            lines.append(f"• <b>{uv['symbol']}</b> ({uv['broker']}, {uv['qty']} sh, planned stop ₹{uv['target_sl']:,.0f}): {_h(uv['error'])}")
        lines.append("")

    if orphan_sweep:
        lines.append(f"🧹 <b>Orphan stops — shares no longer held ({len(orphan_sweep)})</b>")
        for orf in orphan_sweep:
            state = "✅ cancelled" if orf["cancelled"] else f"⏳ will cancel after confirmation ({orf['age_sec']}s seen)"
            lines.append(f"• <b>{orf['symbol']}</b> ({orf['broker']}): {orf['quantity']} sh @ trigger ₹{orf['trigger_price']:,.0f} — {state}")
        lines.append("")

    if not rearmed and not trailed_up and not audit_only and not already_protected and not failed and not critical_alerts \
            and not unverified:
        lines.append("💤 <b>No open swing positions detected across all configured brokers.</b>")
    else:
        lines.append(f"💼 Held {len(all_pos)} · checked {tot_checked} · protected {tot_protected} · "
                     f"trailed {len(trailed_up)} · pending open {len(audit_only)}")
    if ignored_held:
        lines.append(f"🙈 Not managed (config ignored_symbols): {', '.join(sorted(ignored_held))}")

    report_text = "\n".join(lines)

    if notify:
        try:
            from telegram_bot import send_topic_alert
            send_topic_alert("risk_trailing", report_text)   # stop/rearm report: one topic only (was posted to two)
        except Exception as e:
            print(f"Notice: Failed to dispatch rearm card to Telegram: {e}")

    return {
        "status": "success",
        "market_open": market_open,
        "rearmed": rearmed,
        "trailed_up": trailed_up,
        "audit_only": audit_only,
        "already_protected": already_protected,
        "critical_alerts": critical_alerts,
        "failed": failed,
        "unverified": unverified,
        "ignored_held": ignored_held,
        "orphan_sweep": orphan_sweep,
        "report_text": report_text
    }


_ORPHAN_TRACKER = {}  # key: (broker, symbol), value: first_detected_timestamp
_STUCK_SELL_ALERTED = {}  # key: (broker, symbol) -> epoch of last "exit order not filling" alert


def _planned_entry_from_log(sym, broker):
    """
    Planned stop of the most recent BUY order for sym/broker (last 5 days) — used when a LATE FILL (order that
    was still working after the 8s confirmation window, or an after-hours order) turns up as an unprotected,
    untracked position. Returns (stop_loss, target, entry_fill_price) or (0, 0, 0).
    """
    try:
        if not ORDERS_LOG_FILE.is_file():
            return 0.0, 0.0, 0.0
        with open(ORDERS_LOG_FILE, "r", encoding="utf-8") as f:
            logs = json.load(f)
        cutoff = (get_ist_now() - timedelta(days=5)).strftime("%Y-%m-%d")
        for o in reversed(logs):
            if str(o.get("symbol", "")).upper() != sym.upper() or str(o.get("action", "")).upper() != "BUY":
                continue
            if str(o.get("broker", "")).upper() != broker.upper():
                continue
            if str(o.get("status", "")).upper() not in ("PLACED", "SUBMITTED"):
                continue
            if str(o.get("timestamp", ""))[:10] < cutoff:
                break
            sl = float(o.get("initial_stop_loss") or o.get("stop_loss") or 0)
            if sl > 0:
                return sl, float(o.get("target") or 0), float(o.get("fill_price") or o.get("ltp") or 0)
    except Exception:
        pass
    return 0.0, 0.0, 0.0

def run_orphan_position_sentry(auto_rearm=True, grace_seconds=30):
    """
    Continuous 30-Second Sentry Fail-Safe:
    Inspects all live open positions across Upstox, Dhan, and Zerodha.
    If an open position (qty != 0) is detected with NO active GTT or Stop-Loss order on the exchange,
    tracks it. Once it has remained unprotected for > grace_seconds (default 30s):
    1. Immediately auto-submits a fresh GTT Stop-Loss to the broker.
    2. Sends high-priority Emergency Telegram Alert to 'orders' and 'risk_trailing' topics.
    3. Updates orders_log.json and tracked_holdings.json.
    """
    global _ORPHAN_TRACKER
    all_pos, totals, broker_status = fetch_all_positions()
    now_ts = time.time()
    orphans_rearmed = []
    orphans_pending_grace = []
    stuck_exits = []

    cfg = load_config()
    ignored = set(s.upper() for s in cfg.get("ignored_symbols", ["MOTHERSON"]))
    active_keys = set()

    for p in all_pos:
        sym = p.get("symbol", "").upper()
        if not sym or sym in ignored:
            continue
        broker = p.get("broker", "UPSTOX").upper()
        qty = int(p.get("qty", 0))
        if qty == 0:
            continue
        key = (broker, sym)
        active_keys.add(key)

        # Check broker for active pending Stop-Loss order (GTT or regular)
        pending_sl = get_pending_stop_loss_order(sym, broker=broker)
        if pending_sl:
            _ORPHAN_TRACKER.pop(key, None)
            continue

        # Position is UNPROTECTED
        if key not in _ORPHAN_TRACKER:
            _ORPHAN_TRACKER[key] = now_ts
            elapsed = 0
        else:
            elapsed = now_ts - _ORPHAN_TRACKER[key]

        avg_p = float(p.get("avg_price", 0) or 0)
        ltp = float(p.get("ltp", avg_p) or avg_p)
        prod = p.get("product", "MTF")
        tx_type = "SELL" if qty > 0 else "BUY"
        abs_qty = abs(qty)

        # STUCK EXIT: shares are held but a plain SELL order is already working (typically a stop that TRIGGERED but
        # gapped below its limit and never filled). Placing another stop would be rejected/duplicate — alert instead.
        if qty > 0 and elapsed >= grace_seconds and is_market_open():
            pend_sells = list_open_sell_orders(sym, broker)
            if pend_sells:
                _ORPHAN_TRACKER.pop(key, None)
                last_a = _STUCK_SELL_ALERTED.get(key, 0)
                if now_ts - last_a > 1800:
                    _STUCK_SELL_ALERTED[key] = now_ts
                    lines_ps = ", ".join(f"{o['order_id']} ({o['quantity']} shs @ ₹{o['price']:,.2f} {o['order_type']})" for o in pend_sells)
                    msg_ps = (
                        f"🚨 <b>EXIT ORDER NOT FILLING: {sym}</b> ({broker})\n"
                        "━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"You still hold <b>{abs_qty}</b> shs with <b>no stop-loss</b>, but a SELL order is pending: {lines_ps}\n"
                        f"📈 LTP ₹{ltp:,.2f}\n"
                        "This usually means the stop TRIGGERED but the price gapped below its limit, so it never filled.\n"
                        f"👉 <b>/exit {sym}</b> cancels the pending sell and sells at market."
                    )
                    try:
                        from telegram_bot import send_topic_alert
                        send_topic_alert("orders", msg_ps)   # an exit that isn't filling is an order problem
                    except Exception:
                        pass
                stuck_exits.append({"symbol": sym, "broker": broker, "qty": abs_qty, "orders": pend_sells})
                continue

        if elapsed < grace_seconds:
            orphans_pending_grace.append({
                "symbol": sym,
                "broker": broker,
                "qty": abs_qty,
                "elapsed": round(elapsed, 1)
            })
            continue

        # Elapsed >= grace_seconds: AUTO-REARM & ALERT
        target_sl = 0.0
        sl_source = "tracked"
        th = {}
        th_f = SCRIPT_DIR / "tracked_holdings.json"
        if th_f.is_file():
            try:
                with open(th_f, "r", encoding="utf-8") as f:
                    th = json.load(f)
                if sym in th and th[sym].get("sl"):
                    target_sl = float(th[sym]["sl"])
            except Exception:
                th = {}

        # LATE FILL: an order that was still working after the entry confirmation window (or queued after hours)
        # fills later as an untracked, unprotected position. Recover the PLANNED stop from the order log instead of
        # guessing -2.5%, and start tracking it so R/trailing work from the real original stop.
        late_fill_recovered = False
        if target_sl <= 0 and qty > 0:
            plan_sl, plan_tgt, _plan_px = _planned_entry_from_log(sym, broker)
            if plan_sl > 0 and (avg_p <= 0 or plan_sl < avg_p):
                target_sl = plan_sl
                sl_source = "planned stop from order log (late fill)"
                late_fill_recovered = True

        if target_sl <= 0 and avg_p > 0:
            target_sl = round_to_clean_int(avg_p * 0.975 if qty > 0 else avg_p * 1.025)
            sl_source = "default -2.5% (no planned stop found)"

        target_sl = round_to_clean_int(target_sl)

        # Validate exchange rule LTP > target_sl
        if qty > 0 and ltp > 0 and ltp <= target_sl:
            target_sl = round_to_clean_int(ltp * 0.985)

        rearm_ok = False
        rearm_res = None
        day_only = False
        if auto_rearm:
            rearm_ok, rearm_res = place_broker_gtt_stop_loss(
                broker=broker,
                symbol=sym,
                quantity=abs_qty,
                sl_price=target_sl,
                product=prod,
                transaction_type=tx_type
            )
            if not rearm_ok and is_market_open():
                rearm_ok, rearm_res = place_broker_stop_loss(
                    broker=broker,
                    symbol=sym,
                    quantity=abs_qty,
                    sl_price=target_sl,
                    product=prod,
                    transaction_type=tx_type
                )
                day_only = bool(rearm_ok)

        if rearm_ok and late_fill_recovered and sym not in th:
            try:
                update_tracked_holding_on_fill(symbol=sym, broker=broker, product=prod, quantity=abs_qty,
                                               fill_price=avg_p or ltp, sl_price=target_sl,
                                               entry_context=capture_entry_context(sym, entry_path="orphan_sentry"))
            except Exception as _lf_err:
                print(f"Notice tracking late fill {sym}: {_lf_err}")

        if rearm_ok:
            _ORPHAN_TRACKER.pop(key, None)
            oid = str(rearm_res)
            orphans_rearmed.append({
                "symbol": sym,
                "broker": broker,
                "qty": abs_qty,
                "sl": target_sl,
                "order_id": oid,
                "day_only": day_only,
                "sl_source": sl_source
            })
            if day_only:
                protect_line = (f"⚠️ <b>Only a DAY stop could be placed</b> @ <b>₹{target_sl:,.0f}</b> — it EXPIRES at 15:30. "
                                f"The permanent GTT was rejected; the 09:10 rearm will retry. Check it in the broker app.")
            else:
                protect_line = (f"🛡️ <b>Emergency Action:</b> Auto-placed GTT Stop-Loss @ <b>₹{target_sl:,.0f}</b>\n"
                                f"💡 <i>Capital is now safeguarded on the broker server.</i>")
            alert_msg = (
                f"🚨 <b>ORPHAN POSITION AUTO-PROTECTED BY SENTRY</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"📌 <b>{sym}</b> on <b>{broker}</b> had NO active Stop-Loss for {int(elapsed)}s!\n"
                f"{protect_line}\n"
                f"🎯 <b>Order ID:</b> <code>{oid}</code> | <b>Qty:</b> {abs_qty}\n"
                f"🧭 <b>Stop source:</b> {sl_source}"
            )
            try:
                from telegram_bot import send_topic_alert
                send_topic_alert("risk_trailing", alert_msg)   # sentry protection = stop-loss event
            except Exception:
                pass

    # Clean up stale keys in tracker
    for k in list(_ORPHAN_TRACKER.keys()):
        if k not in active_keys:
            _ORPHAN_TRACKER.pop(k, None)

    return {
        "status": "success",
        "orphans_rearmed": orphans_rearmed,
        "orphans_pending_grace": orphans_pending_grace,
        "stuck_exits": stuck_exits
    }


def audit_dead_money_positions(max_days=4, min_r=1.0):
    """
    Evaluates open swing positions for 'Dead Money' capital stagnation.
    If a trade has been held for >= max_days (default 4) and has failed
    to achieve at least min_r (default +1.0R), flags it for capital recycling.
    """
    positions = get_all_open_positions_with_trailing_sl()
    dead_positions = []
    today = datetime.now().date()

    for p in positions:
        sym = p.get("symbol", "").upper()
        entry_date_str = p.get("entry_date") or ""
        holding_days = 0
        if entry_date_str:
            try:
                ed = datetime.strptime(entry_date_str.split()[0], "%Y-%m-%d").date()
                holding_days = count_trading_days(ed, today)
            except Exception:
                pass

        r_mult = float(p.get("r_multiple", 0) or 0)
        pnl_pct = float(p.get("pnl_pct", 0) or 0)

        if holding_days >= max_days and r_mult < min_r:
            dead_positions.append({
                "symbol": sym,
                "broker": p.get("broker", "UPSTOX"),
                "qty": p.get("qty", 0),
                "entry_price": p.get("entry_price", 0),
                "ltp": p.get("ltp", 0),
                "holding_days": holding_days,
                "r_multiple": r_mult,
                "pnl_pct": pnl_pct,
                "initial_sl": p.get("initial_sl", 0),
                "current_sl": p.get("recommended_sl", 0)
            })

    return dead_positions


def sync_tracked_qty(tracked_holdings, live_pos_row, broker_status):
    """Keep tracked_holdings[sym]['qty'] equal to the broker's live quantity (CNC + MTF + T1 are already summed by
    fetch_all_positions). Shares added outside the bot (e.g. 50 MTF bought in the Kite app on top of 51 CNC) never reached
    tracked_holdings, so exits/post-mortems used 51 instead of 101. Entry price / stops / lots are NOT touched.
    Acts only on a healthy-broker live row for the same broker; never on Journal carry-forwards. Returns True if changed."""
    try:
        sym = str(live_pos_row.get("symbol", "")).upper()
        broker = str(live_pos_row.get("broker", "")).upper()
        live_q = int(live_pos_row.get("qty", 0) or 0)
        t = tracked_holdings.get(sym)
        if not t or live_q <= 0 or "JOURNAL" in str(live_pos_row.get("source", "")).upper():
            return False
        if str(t.get("broker", "")).upper() != broker:
            return False
        if not str(broker_status.get(broker.lower(), "")).startswith("OK"):
            return False
        if broker.lower() in _HOLDINGS_FAILED:
            return False
        old_q = int(t.get("qty", 0) or 0)
        if old_q == live_q:
            return False
        t["qty"] = live_q
        t["qty_synced"] = f"{old_q}->{live_q} @ {get_ist_now().strftime('%Y-%m-%d %H:%M')}"
        print(f"🔄 Synced tracked qty {sym} ({broker}): {old_q} -> {live_q} (live broker quantity)")
        return True
    except Exception:
        return False


def get_all_open_positions_with_trailing_sl():
    """
    Consolidates ALL open positions across live brokers (Dhan, Zerodha, Upstox)
    and trade logs/journals, evaluating Trailing Stop-Loss & Risk Breakeven recommendations.
    Returns: list of enriched position dicts.
    """
    live_pos, totals, broker_status = fetch_all_positions()
    try:
        reconcile_and_prune_exited_holdings(live_pos, broker_status)
    except Exception:
        pass
    logged_trades = get_open_trades_from_logs()
    th_file = SCRIPT_DIR / "tracked_holdings.json"
    tracked_holdings = {}
    if th_file.is_file():
        try:
            with open(th_file, "r", encoding="utf-8") as f:
                tracked_holdings = json.load(f)
        except Exception:
            tracked_holdings = {}
    th_dirty = False
    _initial_syms = set(tracked_holdings.keys())  # symbols that existed at load (to avoid resurrecting mid-cycle exits)

    seen_symbols = set()
    enriched = []

    # 1. Process Live Broker Positions first
    for p in live_pos:
        sym = p["symbol"].upper()
        seen_symbols.add(sym)

        entry_p = float(p.get("avg_price", 0) or 0)
        ltp = float(p.get("ltp", 0) or entry_p)
        qty = int(p.get("qty", 0) or 0)
        pnl = float(p.get("pnl", 0) or 0)
        pnl_pct = float(p.get("pnl_pct", 0) or 0)
        broker = p.get("broker", "UNKNOWN")
        product = p.get("product", "MTF")

        # Trade-log metadata. IMPORTANT: two different stops are tracked separately:
        #   initial_sl = ORIGINAL 1R stop (the R base; locked once, never moved by ratchets)
        #   current_sl = latest effective stop (ratcheted; used for danger distance / breach / VaR)
        log_meta = logged_trades.get(sym, {})
        th_entry = tracked_holdings.get(sym, {})
        if sync_tracked_qty(tracked_holdings, p, broker_status):
            th_dirty = True
            th_entry = tracked_holdings.get(sym, {})
        current_sl = round_to_clean_int(log_meta.get("stop_loss", 0) or 0)
        target_p = round_to_clean_int(log_meta.get("target", 0) or 0)

        initial_sl, ini_src, ini_lockable = resolve_initial_stop(log_meta, th_entry)

        # If no original stop is known anywhere, derive a structural guess (NOT locked — recomputed until a real source exists)
        if initial_sl <= 0 and entry_p > 0:
            if "CE" in sym or "PE" in sym or "NIFTY" in sym:
                initial_sl = float(round_to_clean_int(entry_p * 0.70))
            else:
                q, _ = fetch_live_quote(sym)
                dl = float(q.get("day_low", 0) or 0) if q else 0
                if 0 < dl < entry_p and ((entry_p - dl) / entry_p) <= 0.05:
                    initial_sl = float(round_to_clean_int(dl))
                else:
                    initial_sl = float(round_to_clean_int(entry_p * 0.975))

        # Lock a real (sourced) original stop into tracked_holdings so it survives ratchets, rearms and restarts
        if ini_lockable and initial_sl > 0 and entry_p > 0:
            if sym not in tracked_holdings:
                tracked_holdings[sym] = {"broker": broker, "qty": qty, "entry_price": entry_p}
            tracked_holdings[sym]["initial_sl"] = round(initial_sl, 2)
            tracked_holdings[sym]["initial_sl_locked"] = True
            th_entry = tracked_holdings[sym]
            th_dirty = True

        if current_sl <= 0:
            current_sl = round_to_clean_int(initial_sl)

        if target_p <= 0 and entry_p > 0 and initial_sl > 0:
            target_p = round_to_clean_int(entry_p + abs(entry_p - initial_sl) * 2.0)

        # R unit: quantity-weighted across lots when the position was pyramided (R per lot), else entry - original stop
        _lots_rps = lots_risk_per_share(th_entry)
        if _lots_rps:
            risk_per_share = max(0.10, _lots_rps)
        else:
            risk_per_share = max(0.10, abs(entry_p - initial_sl)) if entry_p > 0 and initial_sl > 0 else 1.0
        r_multiple = round((ltp - entry_p) / risk_per_share, 2) if risk_per_share > 0 else 0.0
        dist_to_sl_pct = round(((ltp - current_sl) / ltp) * 100, 2) if ltp > 0 and current_sl > 0 else 99.0

        # Jeff Sun 10 EMA & 20 EMA Trailing Telemetry
        ema_info = get_daily_emas_and_atr(sym)
        ema10 = ema_info.get("ema10")
        ema20 = ema_info.get("ema20")
        sma50 = ema_info.get("sma50")
        atr14 = ema_info.get("atr14")

        dist_ema10_pct = round(((ltp - ema10) / ema10) * 100.0, 2) if ema10 and ltp else None
        dist_ema20_pct = round(((ltp - ema20) / ema20) * 100.0, 2) if ema20 and ltp else None
        atr_stretch = round((ltp - sma50) / atr14, 1) if sma50 and atr14 and atr14 > 0 and ltp else None

        # Peak Price & R-Multiple Tracking (for 30% Give-Back Cap)
        th_entry = tracked_holdings.get(sym, {})
        highest_ltp = float(th_entry.get("highest_ltp", 0.0) or entry_p or ltp)
        # Peak is only raised from 09:30 IST: an opening-minute spike must not define the give-back peak
        if ltp > highest_ltp and peak_sampling_allowed():
            highest_ltp = ltp
            if sym not in tracked_holdings:
                tracked_holdings[sym] = {"broker": broker, "qty": qty, "entry_price": entry_p}
            tracked_holdings[sym]["highest_ltp"] = round(highest_ltp, 2)
            tracked_holdings[sym]["highest_r"] = round(max(0.0, highest_ltp - entry_p) / risk_per_share, 2) if risk_per_share > 0 else 0.0
            th_dirty = True

        # Worst-price (MAE) tracking for the trade log: how far the trade went AGAINST us before/after the stop moved.
        # Not gated at 09:30 (an opening wick is a real adverse excursion that stop design has to survive).
        if ltp > 0 and entry_p > 0 and risk_per_share > 0 and sym in tracked_holdings:
            _t = tracked_holdings[sym]
            _low = float(_t.get("lowest_ltp", 0.0) or entry_p)
            if ltp < _low:
                _t["lowest_ltp"] = round(ltp, 2)
                _t["lowest_r"] = round((ltp - entry_p) / risk_per_share, 2)
                th_dirty = True
            if not _t.get("entry_atr") and atr14 and float(atr14) > 0:
                _t["entry_atr"] = round(float(atr14), 2)   # first-seen daily ATR14: lets the log show stop-distance in ATRs
                th_dirty = True

        peak_gain = max(0.0, highest_ltp - entry_p)
        peak_r = round(peak_gain / risk_per_share, 2) if risk_per_share > 0 else 0.0

        # Determine recommended trailing stop loss
        is_option = "CE" in sym or "PE" in sym or "NIFTY" in sym
        if is_option:
            if pnl_pct >= 100.0:
                recommended_sl = round_to_clean_int(entry_p * 2.0)
                action_badge = "⭐ BOOK 50% & TRAIL"
                action_text = f"Huge option gain (+{pnl_pct:.1f}%)! Book half and trail SL to ₹{recommended_sl:,.0f}"
            elif pnl_pct >= 40.0:
                recommended_sl = round_to_clean_int(entry_p)
                action_badge = "🟢 TRAIL TO COST"
                action_text = f"Solid gain (+{pnl_pct:.1f}%)! Trail SL to entry ₹{entry_p:,.2f} for risk-free trade"
            elif ltp <= current_sl:
                recommended_sl = round_to_clean_int(current_sl)
                action_badge = "🔴 EXIT — SL HIT"
                action_text = f"Option SL breached at ₹{current_sl:,.0f}"
            else:
                recommended_sl = round_to_clean_int(current_sl)
                action_badge = "✅ HOLD"
                action_text = f"Keep SL at ₹{current_sl:,.0f}"
        else:
            if ltp <= current_sl:
                recommended_sl = round_to_clean_int(current_sl)
                action_badge = "🔴 EXIT — SL HIT"
                action_text = f"Stop-Loss breached! Market price ₹{ltp:,.2f} is below SL ₹{current_sl:,.0f}"
            elif dist_to_sl_pct <= 1.0:
                recommended_sl = round_to_clean_int(current_sl)
                action_badge = "🟡 DANGER — NEAR SL"
                action_text = f"Danger! Price is only {dist_to_sl_pct:.1f}% away from SL ₹{current_sl:,.0f}"
            elif r_multiple >= 3.0:
                # Stage 4: Trail full 100% position along 10 EMA or +2.0R locked profit (NO PARTIAL BOOKING)
                ema10_val = round_to_clean_int(ema10) if ema10 else 0
                r2_sl = round_to_clean_int(entry_p + (risk_per_share * 2.0))
                recommended_sl = max(r2_sl, ema10_val)
                if recommended_sl >= ltp:
                    recommended_sl = round_to_clean_int(ltp * 0.985)
                action_badge = "🚀 RIDE 10 EMA (+2.0R TRAIL)"
                action_text = f"Surging +{r_multiple:.1f}R! 100% runner riding 10 EMA (Trail SL: ₹{recommended_sl:,.0f}). No profit booked—letting winner run!"
            elif r_multiple >= 2.0:
                # Stage 3: Lock +1.0R guaranteed profit
                recommended_sl = round_to_clean_int(entry_p + (risk_per_share * 1.0))
                if recommended_sl >= ltp:
                    recommended_sl = round_to_clean_int(ltp * 0.985)
                action_badge = "🔒 LOCK +1.0R PROFIT"
                action_text = f"Up +{r_multiple:.1f}R! Move SL to ₹{recommended_sl:,.0f} (+1.0R locked profit). 100% runner preserved!"
            elif r_multiple >= 1.5:
                # Stage 2: Move to Breakeven (+0.15% fee buffer)
                recommended_sl = round_to_clean_int(entry_p * 1.0015)
                action_badge = "🟢 RISK-FREE (BREAKEVEN)"
                action_text = f"Up +{r_multiple:.1f}R! Move SL to Breakeven ₹{recommended_sl:,.0f} (100% Risk-Free!)"
            elif r_multiple >= 1.0:
                # Stage 1: Cut risk by 50%
                recommended_sl = round_to_clean_int(entry_p - (risk_per_share * 0.5))
                action_badge = "🔵 CUT RISK 50%"
                action_text = f"Up +{r_multiple:.1f}R. Trail SL up to ₹{recommended_sl:,.0f} (-0.5R) to cut initial risk by 50%."
            else:
                recommended_sl = round_to_clean_int(current_sl)
                action_badge = "✅ HOLD — ON TRACK"
                action_text = f"Position healthy. Keep stop at ₹{current_sl:,.0f} (Target: ₹{target_p:,.0f})"

        jeff_badge = action_badge
        jeff_status = action_text

        if not is_option and ema10 and ltp:
            if ltp >= ema10:
                jeff_badge = "🟢 RIDE 10 EMA"
                jeff_status = f"Trending strong above 10 EMA (+{dist_ema10_pct:.1f}% buffer). Hold runner!"
            elif ema20 and ltp >= ema20:
                jeff_badge = "🟡 CAUTION — BELOW 10 EMA"
                jeff_status = f"Below 10 EMA ({dist_ema10_pct:.1f}%). Holding 20 EMA — Watch next-day 5m ORL!"
            else:
                jeff_badge = "🔴 EXIT WARNING"
                jeff_status = f"Trend broken below 10 & 20 EMA ({dist_ema10_pct:.1f}%). Prepare to exit on ORL undercut!"

            if atr_stretch and atr_stretch >= 3.0:
                jeff_status += f" | ⚠️ Extended (+{atr_stretch}x ATR from 50MA) — Tighten trail!"

        is_short = qty < 0
        raw_be = entry_p * (0.9985 if is_short else 1.0015)
        breakeven_p = round_to_clean_int(raw_be)
        if not is_option and (r_multiple >= 1.5 or pnl_pct >= 2.5):
            if is_short:
                recommended_sl = min(recommended_sl, breakeven_p) if recommended_sl > 0 else breakeven_p
            else:
                recommended_sl = max(recommended_sl, breakeven_p)
            if "HOLD" in action_badge:
                action_badge = "🟢 TRAIL TO BREAKEVEN"
                action_text = f"Target milestone (+{r_multiple:.1f}R)! Move SL to Breakeven ₹{breakeven_p:,.0f} (Risk-Free!)"

        # VOLATILITY NOISE FLOOR for the peak-based rules (A, B, C): they may never tighten the exchange-resident
        # stop closer than PEAK_RULE_ATR_FLOOR_MULT x daily ATR14 to the current/last price. At the 15:20 rearm and the
        # 09:10 rearm ltp ~= last close, so the stop that has to survive the open is never inside normal daily noise.
        # The staged locks (breakeven / +1R / +2R, applied above) are floored right below, with the same distance.
        _atr_for_floor = float(atr14) if (atr14 and float(atr14) > 0) else (ltp * PEAK_RULE_FALLBACK_ATR_PCT / 100.0)
        peak_rule_floor = round_to_clean_int(ltp - PEAK_RULE_ATR_FLOOR_MULT * _atr_for_floor) if ltp > 0 else 0

        # STAGED-RUNG ATR FLOOR: a rung may only tighten the stop to within one daily ATR of price (never below the
        # current stop, never lowering it). Consistent with the peak rules; see STAGED_RUNG_ATR_FLOOR.
        try:
            staged_floor_on = bool((load_config() or {}).get("staged_rung_atr_floor", STAGED_RUNG_ATR_FLOOR))
        except Exception:
            staged_floor_on = STAGED_RUNG_ATR_FLOOR
        staged_floor_applied = False
        if staged_floor_on and not is_option and not is_short and ltp > 0:
            _ft, staged_floor_applied = floor_staged_target(recommended_sl, current_sl, ltp, atr14, enabled=True)
            if staged_floor_applied:
                _unfloored = recommended_sl
                recommended_sl = round_to_clean_int(_ft)
                action_badge = f"{action_badge} • ATR-FLOORED"
                action_text += (f" | ATR floor: rung ₹{_unfloored:,.0f} held to ₹{recommended_sl:,.0f} "
                                f"(≥1 ATR ₹{(atr14 or 0):,.1f} below price)")

        # Rule A: 30% Peak Give-Back Cap (Guarantees locking 70% of peak gains once peak_r >= 2.5)
        if peak_r >= 2.5 and not is_option and not is_short:
            give_back_sl = round_to_clean_int(entry_p + (peak_gain * 0.70))
            if give_back_sl >= ltp:
                give_back_sl = round_to_clean_int(ltp * 0.985)
            give_back_sl = min(give_back_sl, peak_rule_floor)  # volatility noise floor
            if give_back_sl > recommended_sl:
                recommended_sl = give_back_sl
                action_badge = "🛡️ 30% PROFIT CAP"
                action_text = f"Peak reached +{peak_r:.1f}R (₹{highest_ltp:,.2f})! Locking 70% of peak gain (SL: ₹{give_back_sl:,.0f}). No give-back!"

        # Rule B: Parabolic Climax Switch (Tighten trail to 5 EMA when stretched >= 8.0% above 10 EMA)
        ema5 = ema_info.get("ema5")
        if not is_option and not is_short and dist_ema10_pct is not None and dist_ema10_pct >= 8.0 and ema5:
            parabolic_sl = round_to_clean_int(ema5)
            if parabolic_sl >= ltp:
                parabolic_sl = round_to_clean_int(ltp * 0.985)
            parabolic_sl = min(parabolic_sl, peak_rule_floor)  # volatility noise floor
            if parabolic_sl > recommended_sl:
                recommended_sl = parabolic_sl
                action_badge = "⚡ PARABOLIC 5 EMA TRAIL"
                action_text = f"Parabolic surge (+{dist_ema10_pct:.1f}% above 10 EMA)! Trail tightened to 5 EMA (₹{recommended_sl:,.0f}) to secure climax gains."

        # Rule C: Day-1 Spurt Shield (If entered today and intraday gain >= +2.5R, lock windfall into close)
        entry_date = th_entry.get("entry_date", "")
        today_str = datetime.now().strftime("%Y-%m-%d")
        if not is_option and not is_short and entry_date == today_str and r_multiple >= 2.5:
            day1_sl = round_to_clean_int(entry_p + (risk_per_share * 1.5))
            if day1_sl >= ltp:
                day1_sl = round_to_clean_int(ltp * 0.985)
            day1_sl = min(day1_sl, peak_rule_floor)  # volatility noise floor
            if day1_sl > recommended_sl:
                recommended_sl = day1_sl
                action_badge = "🚀 DAY-1 SPURT SHIELD"
                action_text = f"Day-1 Surge (+{r_multiple:.1f}R)! Locking +1.5R windfall gain (SL: ₹{day1_sl:,.0f}) into close."

        # Persist trailing rule & stop metadata to tracked_holdings for post-mortem analytics
        if sym in tracked_holdings:
            tracked_holdings[sym]["last_trail_rule"] = action_badge
            tracked_holdings[sym]["recommended_sl"] = recommended_sl
            # Never overwrite a locked original stop (this line used to re-write the ratcheted value every cycle)
            if initial_sl > 0 and not tracked_holdings[sym].get("initial_sl_locked"):
                tracked_holdings[sym]["initial_sl"] = round(initial_sl, 2)
            if target_p > 0:
                tracked_holdings[sym]["target"] = target_p
            th_dirty = True

        # Value at Risk (Current SL vs Recommended SL)
        if is_short:
            if initial_sl <= entry_p and initial_sl > 0:
                var_inr = 0.0
                var_pct = 0.0
            else:
                var_inr = max(0.0, round((initial_sl - entry_p) * abs(qty), 2)) if entry_p > 0 else 0.0
                var_pct = round(((initial_sl - entry_p) / entry_p) * 100, 2) if entry_p > 0 else 0.0

            if recommended_sl <= entry_p and recommended_sl > 0:
                rec_var_inr = 0.0
                rec_var_pct = 0.0
            else:
                rec_var_inr = max(0.0, round((recommended_sl - entry_p) * abs(qty), 2)) if entry_p > 0 else 0.0
                rec_var_pct = round(((recommended_sl - entry_p) / entry_p) * 100, 2) if entry_p > 0 else 0.0
        else:
            # Value at risk = risk against the CURRENT stop (0 once the stop is at/above entry)
            if current_sl >= entry_p and entry_p > 0:
                var_inr = 0.0
                var_pct = 0.0
            else:
                var_inr = max(0.0, round((entry_p - current_sl) * qty, 2)) if entry_p > 0 else 0.0
                var_pct = round(((entry_p - current_sl) / entry_p) * 100, 2) if entry_p > 0 else 0.0

            if recommended_sl >= entry_p and entry_p > 0:
                rec_var_inr = 0.0
                rec_var_pct = 0.0
            else:
                rec_var_inr = max(0.0, round((entry_p - recommended_sl) * qty, 2)) if entry_p > 0 else 0.0
                rec_var_pct = round(((entry_p - recommended_sl) / entry_p) * 100, 2) if entry_p > 0 else 0.0

        enriched.append({
            "symbol": sym,
            "broker": broker,
            "product": product,
            "exchange": p.get("exchange", "NSE"),
            "source": p.get("source", "LIVE BROKER"),
            "qty": qty,
            "entry_price": entry_p,
            "ltp": ltp,
            "pnl": pnl,
            "pnl_pct": pnl_pct,
            "initial_sl": initial_sl,          # ORIGINAL 1R stop (R base)
            "current_sl": current_sl,          # latest effective stop (ratcheted)
            "risk_per_share": round(risk_per_share, 4),  # R unit (lot-weighted)
            "initial_sl_source": ini_src,
            "target": target_p,
            "recommended_sl": recommended_sl,
            "breakeven_sl": breakeven_p,
            "value_at_risk": var_inr,
            "var_pct": var_pct,
            "rec_value_at_risk": rec_var_inr,
            "rec_var_pct": rec_var_pct,
            "is_risk_free": bool(var_inr <= 0),
            "r_multiple": r_multiple,
            "dist_to_sl_pct": dist_to_sl_pct,
            "action_badge": action_badge,
            "action_text": action_text,
            "ema10": ema10,
            "ema20": ema20,
            "sma50": sma50,
            "atr14": atr14,
            "dist_ema10_pct": dist_ema10_pct,
            "dist_ema20_pct": dist_ema20_pct,
            "atr_stretch": atr_stretch,
            "highest_ltp": highest_ltp,
            "highest_r": peak_r,
            "ema5": ema5,
            "jeff_badge": jeff_badge,
            "jeff_status": jeff_status,
            # ATR-floor telemetry for the surveillance worker (so it floors its own rung targets identically)
            "atr_floor_stop": peak_rule_floor,
            "staged_floor_on": bool(staged_floor_on),
            "staged_floor_applied": bool(staged_floor_applied)
        })

    # 2. Process any logged trades that are NOT already in live broker accounts
    for sym, log_item in logged_trades.items():
        if sym in seen_symbols:
            continue
        # If the broker is connected and healthy, and didn't report this symbol,
        # it means the position has been exited in the broker! Never treat as open!
        # Real broker of the trade: Journal rows carry broker="JOURNAL" (a source tag, never a broker_status key), so the
        # old check below could never fire for them and exited trades stayed "open" until the next journal sync.
        broker_name = (str(log_item.get("journal_broker") or "").lower()
                       or str((tracked_holdings.get(sym) or {}).get("broker") or "").lower()
                       or str(log_item.get("broker", "")).lower())
        if broker_name in broker_status and broker_status[broker_name].startswith("OK") and broker_name not in _HOLDINGS_FAILED:
            continue
        if broker_name in ("", "journal", "broker", "unknown"):
            # broker unknown: broker truth still applies when every queried broker answered cleanly
            _vals = list(broker_status.values())
            if (any(v.startswith("OK") for v in _vals) and not any(v.startswith("Error") for v in _vals)
                    and not _HOLDINGS_FAILED):
                continue
        entry_p = float(log_item.get("entry_price", 0) or 0)
        qty = int(log_item.get("qty", 0) or 0)
        # Prefer the original stop as the R base (current/ratcheted stop only as a last resort)
        initial_sl = round_to_clean_int(log_item.get("initial_stop_loss") or log_item.get("stop_loss", 0) or 0)
        target_p = round_to_clean_int(log_item.get("target", 0) or 0)
        if entry_p <= 0 or qty <= 0:
            continue

        # Per-symbol peak telemetry (previously these were only bound inside the live-position loop above:
        # UnboundLocalError when no live positions, or the previous symbol's values otherwise)
        _th2 = tracked_holdings.get(sym, {})
        highest_ltp = float(_th2.get("highest_ltp", 0.0) or entry_p)
        ema5 = None

        q, _ = fetch_live_quote(sym)
        ltp = float(q.get("ltp", 0) or entry_p) if q else entry_p
        pnl = round((ltp - entry_p) * qty, 2)
        pnl_pct = round(((ltp - entry_p) / entry_p) * 100, 2)

        if initial_sl <= 0:
            initial_sl = round_to_clean_int(entry_p * 0.975)
        if target_p <= 0:
            target_p = round_to_clean_int(entry_p + abs(entry_p - initial_sl) * 2.0)

        risk_per_share = max(0.10, abs(entry_p - initial_sl))
        r_multiple = round((ltp - entry_p) / risk_per_share, 2)
        dist_to_sl_pct = round(((ltp - initial_sl) / ltp) * 100, 2) if ltp > 0 else 99.0
        peak_r = round(max(0.0, highest_ltp - entry_p) / risk_per_share, 2) if risk_per_share > 0 else 0.0

        if ltp <= initial_sl:
            recommended_sl = round_to_clean_int(initial_sl)
            action_badge = "🔴 EXIT — SL HIT"
            action_text = f"Stop-Loss breached! Market price ₹{ltp:,.2f} is below SL ₹{initial_sl:,.0f}"
        elif dist_to_sl_pct <= 1.0:
            recommended_sl = round_to_clean_int(initial_sl)
            action_badge = "🟡 DANGER — NEAR SL"
            action_text = f"Danger! Price is only {dist_to_sl_pct:.1f}% away from SL ₹{initial_sl:,.0f}"
        elif r_multiple >= 3.0 or pnl_pct >= 6.0:
            recommended_sl = round_to_clean_int(entry_p + (risk_per_share * 1.5))
            action_badge = "⭐ BOOK 50% & TRAIL"
            action_text = f"Up +{r_multiple:.1f}R! Book 50% partial profit and trail SL to ₹{recommended_sl:,.0f}"
        elif r_multiple >= 1.8 or pnl_pct >= 3.0:
            recommended_sl = round_to_clean_int(entry_p)
            action_badge = "🟢 TRAIL TO COST"
            action_text = f"Up +{r_multiple:.1f}R! Move SL to Breakeven ₹{recommended_sl:,.0f} (Risk-Free!)"
        elif r_multiple >= 1.0 or pnl_pct >= 1.5:
            recommended_sl = round_to_clean_int(entry_p - (risk_per_share * 0.5))
            action_badge = "🔵 CUT RISK 50%"
            action_text = f"Up +{r_multiple:.1f}R. Trail SL up to ₹{recommended_sl:,.0f} to cut risk by 50%"
        else:
            recommended_sl = round_to_clean_int(initial_sl)
            action_badge = "✅ HOLD — ON TRACK"
            action_text = f"Position healthy. Keep stop at ₹{initial_sl:,.0f}"

        ema_info = get_daily_emas_and_atr(sym)
        ema5 = ema_info.get("ema5")
        ema10 = ema_info.get("ema10")
        ema20 = ema_info.get("ema20")
        sma50 = ema_info.get("sma50")
        atr14 = ema_info.get("atr14")

        dist_ema10_pct = round(((ltp - ema10) / ema10) * 100.0, 2) if ema10 and ltp else None
        dist_ema20_pct = round(((ltp - ema20) / ema20) * 100.0, 2) if ema20 and ltp else None
        atr_stretch = round((ltp - sma50) / atr14, 1) if sma50 and atr14 and atr14 > 0 and ltp else None

        jeff_badge = action_badge
        jeff_status = action_text

        if ema10 and ltp:
            if ltp >= ema10:
                jeff_badge = "🟢 RIDE 10 EMA"
                jeff_status = f"Trending strong above 10 EMA (+{dist_ema10_pct:.1f}% buffer). Hold runner!"
            elif ema20 and ltp >= ema20:
                jeff_badge = "🟡 CAUTION — BELOW 10 EMA"
                jeff_status = f"Below 10 EMA ({dist_ema10_pct:.1f}%). Holding 20 EMA — Watch next-day 5m ORL!"
            else:
                jeff_badge = "🔴 EXIT WARNING"
                jeff_status = f"Trend broken below 10 & 20 EMA ({dist_ema10_pct:.1f}%). Prepare to exit on ORL undercut!"

            if atr_stretch and atr_stretch >= 3.0:
                jeff_status += f" | ⚠️ Extended (+{atr_stretch}x ATR from 50MA) — Tighten trail!"

        raw_be = entry_p * 1.0015
        breakeven_p = round_to_clean_int(raw_be)
        if r_multiple >= 1.5 or pnl_pct >= 2.5:
            recommended_sl = max(recommended_sl, breakeven_p)
            if "HOLD" in action_badge:
                action_badge = "🟢 TRAIL TO BREAKEVEN"
                action_text = f"Target milestone (+{r_multiple:.1f}R)! Move SL to Breakeven ₹{breakeven_p:,.0f} (Risk-Free!)"

        # Value at Risk (Current SL vs Recommended SL)
        if initial_sl >= entry_p:
            var_inr = 0.0
            var_pct = 0.0
        else:
            var_inr = round((entry_p - initial_sl) * qty, 2)
            var_pct = round(((entry_p - initial_sl) / entry_p) * 100, 2) if entry_p > 0 else 0.0

        if recommended_sl >= entry_p:
            rec_var_inr = 0.0
            rec_var_pct = 0.0
        else:
            rec_var_inr = round((entry_p - recommended_sl) * qty, 2)
            rec_var_pct = round(((entry_p - recommended_sl) / entry_p) * 100, 2) if entry_p > 0 else 0.0

        enriched.append({
            "symbol": sym,
            "broker": log_item.get("broker", "LOGGED"),
            "product": log_item.get("product", "LOG"),
            "source": log_item.get("source", "TRADE LOG"),
            "qty": qty,
            "entry_price": entry_p,
            "ltp": ltp,
            "pnl": pnl,
            "pnl_pct": pnl_pct,
            "initial_sl": initial_sl,
            "target": target_p,
            "recommended_sl": recommended_sl,
            "breakeven_sl": breakeven_p,
            "value_at_risk": var_inr,
            "var_pct": var_pct,
            "rec_value_at_risk": rec_var_inr,
            "rec_var_pct": rec_var_pct,
            "is_risk_free": bool(var_inr <= 0),
            "r_multiple": r_multiple,
            "dist_to_sl_pct": dist_to_sl_pct,
            "action_badge": action_badge,
            "action_text": action_text,
            "ema10": ema10,
            "ema20": ema20,
            "sma50": sma50,
            "atr14": atr14,
            "dist_ema10_pct": dist_ema10_pct,
            "dist_ema20_pct": dist_ema20_pct,
            "atr_stretch": atr_stretch,
            "highest_ltp": highest_ltp,
            "highest_r": peak_r,
            "ema5": ema5,
            "jeff_badge": jeff_badge,
            "jeff_status": jeff_status
        })

    if th_dirty:
        # Field-level merge onto the CURRENT file on disk: this function runs slow network calls between its
        # initial load and this write, so a whole-file overwrite could erase a fill (and its lots / locked
        # original stop) written meanwhile by update_tracked_holding_on_fill.
        try:
            _owned = ("highest_ltp", "highest_r", "last_trail_rule", "recommended_sl",
                      "initial_sl", "initial_sl_locked", "target")
            try:
                with open(th_file, "r", encoding="utf-8") as f:
                    disk_th = json.load(f)
                if not isinstance(disk_th, dict):
                    disk_th = {}
            except Exception:
                disk_th = {}
            for _s, _meta in tracked_holdings.items():
                if _s in disk_th:
                    for _k in _owned:
                        if _k in _meta:
                            # never let a stale in-memory copy unlock / overwrite a locked original stop on disk
                            if _k in ("initial_sl", "initial_sl_locked") and disk_th[_s].get("initial_sl_locked") \
                                    and not _meta.get("initial_sl_locked"):
                                continue
                            disk_th[_s][_k] = _meta[_k]
                elif _s not in _initial_syms:
                    disk_th[_s] = _meta  # created by this function (no tracked entry before)
            atomic_write_json(th_file, disk_th)
        except Exception:
            pass

    return enriched


# ---------------------------------------------------------
# Multi-Broker Capital & Funds Management
# ---------------------------------------------------------
def fetch_broker_funds():
    """
    Queries live available cash and margin across Dhan, Upstox, and Zerodha.
    Returns:
        dict with broker breakdowns and combined totals.
    """
    cfg = load_config()
    funds = {
        "dhan": {"enabled": False, "available_cash": 0.0, "collateral": 0.0, "utilized": 0.0, "withdrawable": 0.0, "error": None},
        "upstox": {"enabled": False, "available_margin": 0.0, "used_margin": 0.0, "error": None},
        "zerodha": {"enabled": False, "available_cash": 0.0, "live_balance": 0.0, "collateral": 0.0, "utilized": 0.0, "error": None},
        "total_available_margin": 0.0
    }

    # 1. DhanHQ Margin & Funds
    dhan = cfg.get("dhan", {})
    d_token = dhan.get("access_token", "").strip()
    d_client = dhan.get("client_id", "").strip()
    if d_token and d_client:
        funds["dhan"]["enabled"] = True
        try:
            req = urllib.request.Request("https://api.dhan.co/v2/fundlimit", headers={
                "access-token": d_token,
                "client-id": d_client,
                "Accept": "application/json",
                "User-Agent": "Jarvis-Order-Engine"
            })
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode())
                avail = float(data.get("availabelBalance", 0) or data.get("availMargin", 0) or 0)
                funds["dhan"]["available_cash"] = round(avail, 2)
                funds["dhan"]["collateral"] = round(float(data.get("collateralAmount", 0) or 0), 2)
                funds["dhan"]["utilized"] = round(float(data.get("utilizedAmount", 0) or 0), 2)
                funds["dhan"]["withdrawable"] = round(float(data.get("withdrawableBalance", 0) or 0), 2)
                funds["total_available_margin"] += avail
        except Exception as e:
            funds["dhan"]["error"] = str(e)

    # 2. Upstox Pro Funds & Margin
    upstox = cfg.get("upstox", {})
    u_token = upstox.get("access_token", "").strip()
    if u_token:
        funds["upstox"]["enabled"] = True
        try:
            req = urllib.request.Request("https://api.upstox.com/v2/user/get-funds-and-margin", headers={
                "Authorization": f"Bearer {u_token}",
                "Accept": "application/json",
                "User-Agent": "Jarvis-Order-Engine"
            })
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode())
                eq = data.get("data", {}).get("equity", {})
                avail = float(eq.get("available_margin", 0) or 0)
                funds["upstox"]["available_margin"] = round(avail, 2)
                funds["upstox"]["used_margin"] = round(float(eq.get("used_margin", 0) or 0), 2)
                funds["total_available_margin"] += avail
        except Exception as e:
            funds["upstox"]["error"] = str(e)

    # 3. Zerodha Kite Funds & Margin
    zerodha = cfg.get("zerodha", {})
    z_key = zerodha.get("api_key", "").strip()
    z_token = zerodha.get("access_token", "").strip()
    if z_key and z_token:
        funds["zerodha"]["enabled"] = True
        try:
            req = urllib.request.Request("https://api.kite.trade/user/margins", headers={
                "Authorization": f"token {z_key}:{z_token}",
                "User-Agent": "Jarvis-Order-Engine"
            })
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode())
                eq = data.get("data", {}).get("equity", {})
                avail_data = eq.get("available", {})
                live_bal = float(avail_data.get("live_balance", 0) or avail_data.get("cash", 0) or 0)
                funds["zerodha"]["available_cash"] = round(float(avail_data.get("cash", 0) or 0), 2)
                funds["zerodha"]["live_balance"] = round(live_bal, 2)
                funds["zerodha"]["collateral"] = round(float(avail_data.get("collateral", 0) or 0), 2)
                funds["zerodha"]["utilized"] = round(float(eq.get("utilised", {}).get("debits", 0) or 0), 2)
                funds["total_available_margin"] += live_bal
        except Exception as e:
            funds["zerodha"]["error"] = str(e)

    funds["total_available_margin"] = round(funds["total_available_margin"], 2)
    return funds


if __name__ == "__main__":
    test_sym = sys.argv[1] if len(sys.argv) > 1 else "RELIANCE"
    b = sys.argv[2] if len(sys.argv) > 2 else get_default_broker()
    print(f"Testing quote and calculation for {test_sym} on {b.upper()}...")
    q, err = fetch_live_quote(test_sym)
    if err:
        print(f"❌ Error: {err}")
    else:
        print("✅ Quote received:", q)
        sizing = calculate_order_sizing(q, "agg", "lod")
        print("\n📊 Calculated Sizing:")
        for k, v in sizing.items():
            print(f"  {k}: {v}")
        if b == "dhan":
            sec_id = resolve_dhan_security_id(test_sym)
            print(f"  Dhan Security ID: {sec_id}")
