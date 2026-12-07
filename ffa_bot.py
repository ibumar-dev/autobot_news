#!/usr/bin/env python3
"""
FFA Bot - Forex Fundamental Analysis robot.

Builds a daily "FOREX MARKET UPDATE" in a fixed format from live data:
  * Prices & trend  : Yahoo Finance (yfinance), Stooq CSV as fallback / cross-check
  * Calendar        : Forex Factory weekly JSON feed (free, no key)
  * News & themes   : public RSS feeds (FXStreet, BBC, CNBC, Al Jazeera, OilPrice)
  * Manual events   : extra_events.json (e.g. OPEC Monthly Oil Report dates)
  * Optional polish : Claude API (set ANTHROPIC_API_KEY and pass --llm)

Nothing is invented: if a price cannot be verified the bot prints
"level unconfirmed" and adds a data note at the bottom.

Usage examples
  python ffa_bot.py --setup               # one-time: connect Telegram
  python ffa_bot.py                       # build report, print it, send to Telegram if connected
  python ffa_bot.py --pairs all           # majors + all crosses + gold + oil
  python ffa_bot.py --pairs EURUSD,GBPJPY # custom list
  python ffa_bot.py --telegram --save     # send to Telegram and save a .txt copy
  python ffa_bot.py --daemon --at 07:30   # run every day at 07:30 (TIMEZONE)
  python ffa_bot.py --demo                # offline test with synthetic data
"""
from __future__ import annotations

import argparse
import io
import json
import logging
import math
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import subprocess
import zlib

for _stream in (sys.stdout, sys.stderr):          # Windows defaults to cp1252, which cannot print emoji
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
from concurrent.futures import ThreadPoolExecutor

import importlib.util

REQUIRED = {"requests": "requests", "pandas": "pandas", "numpy": "numpy",
            "yfinance": "yfinance", "feedparser": "feedparser"}


def ensure_packages():
    """First run: install any missing package. Never crash if pip is unavailable."""
    missing = [pip for mod, pip in REQUIRED.items() if importlib.util.find_spec(mod) is None]
    if not missing:
        return
    print("Installing required packages (one time, about a minute): " + ", ".join(missing), flush=True)
    for extra in ([], ["--user"]):
        try:
            subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", *extra, *missing])
            break
        except Exception as exc:
            last = exc
    else:
        print(f"WARNING: could not install {missing}: {last}\n"
              f"Run manually:  {sys.executable} -m pip install {' '.join(missing)}", file=sys.stderr)


ensure_packages()
import requests

log = logging.getLogger("ffa")


def load_env(path: str = ".env"):
    """Minimal .env loader (no python-dotenv needed)."""
    p = Path(path)
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
TIMEZONE = os.getenv("TIMEZONE", "Africa/Lagos")
CACHE_DIR = Path(os.getenv("FFA_CACHE", ".ffa_cache"))
HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (FFA-Bot; +https://example.local)"}
MAX_STALE_DAYS = 4            # last daily bar older than this => "unconfirmed"
CROSSCHECK_TOLERANCE = 0.5    # % difference allowed between Yahoo and Stooq
NEWS_MAX_AGE_H = 36

CALENDAR_URLS = [
    "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
    "https://nfs.faireconomy.media/ff_calendar_nextweek.json",
]

NEWS_FEEDS = [
    "https://www.fxstreet.com/rss/news",
    "https://oilprice.com/rss/main",
    "https://www.aljazeera.com/xml/rss/all.xml",
    "http://feeds.bbci.co.uk/news/business/rss.xml",
    "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=10000664",
]

CCY_FLAG = {"USD": "🇺🇸", "EUR": "🇪🇺", "GBP": "🇬🇧", "JPY": "🇯🇵",
            "CHF": "🇨🇭", "CAD": "🇨🇦", "AUD": "🇦🇺", "NZD": "🇳🇿"}
CCY_NAME = {"USD": "US Dollar", "EUR": "euro", "GBP": "pound", "JPY": "yen",
            "CHF": "franc", "CAD": "Canadian dollar", "AUD": "Australian dollar",
            "NZD": "New Zealand dollar"}
CCY_IMPACT_WORDS = {"USD": "the dollar", "EUR": "the euro", "GBP": "the pound", "JPY": "the yen",
                    "CHF": "the franc", "CAD": "the Canadian dollar",
                    "AUD": "the Australian dollar", "NZD": "the kiwi"}

MAJORS = ["EURUSD", "GBPUSD", "USDJPY", "USDCHF", "USDCAD", "AUDUSD", "NZDUSD"]
CROSSES = ["EURGBP", "EURJPY", "EURCHF", "EURCAD", "EURAUD", "EURNZD",
           "GBPJPY", "GBPCHF", "GBPCAD", "GBPAUD", "GBPNZD",
           "AUDJPY", "AUDCAD", "AUDCHF", "AUDNZD",
           "CADJPY", "CADCHF", "CHFJPY", "NZDJPY", "NZDCAD", "NZDCHF"]

# Stock indices: key -> (label, flag, yahoo ticker, stooq symbol, rounding step)
INDICES = {
    "US30":   ("US30 (Dow)",        "🇺🇸", "^DJI",   "^dji", 10),
    "US500":  ("US500 (S&P 500)",   "🇺🇸", "^GSPC",  "^spx", 5),
    "NAS100": ("NAS100 (Nasdaq)",   "🇺🇸", "^NDX",   "^ndx", 10),
    "GER40":  ("GER40 (DAX)",       "🇩🇪", "^GDAXI", "^dax", 10),
    "UK100":  ("UK100 (FTSE 100)",  "🇬🇧", "^FTSE",  "^ukx", 5),
}
EXTRA_DEFAULT = ["XAUUSD", "BRENT", "BTCUSD", *INDICES]

ALL28 = MAJORS + CROSSES   # every pair among the 8 major currencies; drives the strength meter

# --------------------------------------------------------------------------- #
# Instruments
# --------------------------------------------------------------------------- #
def make_spec(key: str) -> dict:
    key = key.upper().replace("/", "")
    if key == "DXY":
        return {"key": key, "kind": "index", "label": "DXY", "yahoo": ["DX-Y.NYB"], "stooq": None, "dp": 2}
    if key == "XAUUSD":
        return {"key": key, "kind": "metal", "label": "XAU/USD", "flag": "💎",
                "yahoo": ["XAUUSD=X", "GC=F"], "stooq": "xauusd", "dp": 0}
    if key == "XAGUSD":
        return {"key": key, "kind": "metal2", "label": "XAG/USD", "flag": "🥈",
                "yahoo": ["XAGUSD=X", "SI=F"], "stooq": "xagusd", "dp": 2}
    if key in INDICES:
        lab, flag, yh, sq, step = INDICES[key]
        return {"key": key, "kind": "stock_index", "label": lab, "flag": flag,
                "yahoo": [yh], "stooq": sq, "dp": 0, "step": step}
    if key == "BTCUSD":
        return {"key": key, "kind": "crypto", "label": "BTC/USD", "flag": "₿",
                "yahoo": ["BTC-USD"], "stooq": "btcusd", "dp": 0}
    if key == "BRENT":
        return {"key": key, "kind": "energy", "label": "OIL", "flag": "🛢️",
                "yahoo": ["BZ=F"], "stooq": None, "dp": 0}
    if len(key) != 6 or key[:3] not in CCY_FLAG or key[3:] not in CCY_FLAG:
        raise ValueError(f"Unsupported instrument: {key}")
    base, quote = key[:3], key[3:]
    flag = CCY_FLAG[quote] if base == "USD" else CCY_FLAG[base]
    return {"key": key, "kind": "fx", "base": base, "quote": quote, "label": f"{base}/{quote}",
            "flag": flag, "yahoo": [f"{key}=X"], "stooq": key.lower(),
            "dp": 2 if "JPY" in key else 4}


def resolve_pairs(arg: str) -> list[str]:
    arg = (arg or "default").strip().lower()
    if arg == "default":
        return MAJORS + EXTRA_DEFAULT
    if arg == "majors":
        return MAJORS
    if arg == "all":
        return MAJORS + CROSSES + EXTRA_DEFAULT
    return [p.strip().upper().replace("/", "") for p in arg.split(",") if p.strip()]


# --------------------------------------------------------------------------- #
# Market data
# --------------------------------------------------------------------------- #
def _to_frame(df):
    import pandas as pd
    df = df.copy()
    df.columns = [str(c).title() for c in df.columns]
    df = df[["Open", "High", "Low", "Close"]].dropna(subset=["Close"])
    if df.index.tz is not None:
        df.index = df.index.tz_localize(None)
    return df.sort_index() if isinstance(df, pd.DataFrame) else df


def fetch_yahoo(tickers: list[str]):
    try:
        import yfinance as yf
    except ImportError:
        log.warning("yfinance not installed - using Stooq only")
        return None, None
    for t in tickers:
        try:
            df = yf.Ticker(t).history(period="2y", interval="1d", auto_adjust=False)
            if df is not None and len(df) >= 60:
                return _to_frame(df), f"yahoo:{t}"
        except Exception as exc:  # network / delisted / rate-limit
            log.warning("Yahoo %s failed: %s", t, exc)
    return None, None


def fetch_stooq(symbol: str | None):
    if not symbol:
        return None, None
    try:
        import pandas as pd
        r = requests.get(f"https://stooq.com/q/d/l/?s={symbol}&i=d", headers=HTTP_HEADERS, timeout=20)
        r.raise_for_status()
        df = pd.read_csv(io.StringIO(r.text), parse_dates=["Date"], index_col="Date")
        if len(df) >= 60:
            return _to_frame(df.tail(520)), f"stooq:{symbol}"
    except Exception as exc:
        log.warning("Stooq %s failed: %s", symbol, exc)
    return None, None


def demo_history(key: str):
    """Synthetic data for offline tests (--demo). Never use for trading."""
    import numpy as np
    import pandas as pd
    usd_val = {"USD": 1.0, "EUR": 1.116, "GBP": 1.321, "JPY": 1 / 158.4, "CHF": 1 / 0.80,
               "CAD": 1 / 1.40, "AUD": 0.66, "NZD": 0.60}
    if len(key) == 6 and key[:3] in usd_val and key[3:] in usd_val:
        base = usd_val[key[:3]] / usd_val[key[3:]]
    else:
        base = {"XAUUSD": 4185, "XAGUSD": 60.7, "BRENT": 105.5, "DXY": 102.5, "BTCUSD": 95000,
                "US30": 47000, "US500": 6800, "NAS100": 25000, "GER40": 24000, "UK100": 9700}.get(key, 1.0)
    rng = np.random.default_rng(zlib.crc32(key.encode()))
    drift = {"EURUSD": -0.0004, "GBPUSD": -0.0003, "USDJPY": 0.0004, "DXY": 0.0004}.get(key, 0.0002)
    n = 520
    rets = rng.normal(drift, 0.004, n)
    path = base * np.exp(np.cumsum(rets) - np.cumsum(rets)[-1])
    idx = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=n)
    close = pd.Series(path, index=idx)
    return pd.DataFrame({"Open": close.shift(1).fillna(close), "High": close * 1.003,
                         "Low": close * 0.997, "Close": close}), "demo"


def get_history(spec: dict, demo=False, verify=False):
    note = None
    if demo:
        df, src = demo_history(spec["key"])
        return df, src, note
    df, src = fetch_yahoo(spec["yahoo"])
    if df is None:
        df, src = fetch_stooq(spec["stooq"])
    elif verify and spec["stooq"]:
        alt, _ = fetch_stooq(spec["stooq"])
        if alt is not None:
            diff = abs(df["Close"].iloc[-1] / alt["Close"].iloc[-1] - 1) * 100
            if diff > CROSSCHECK_TOLERANCE:
                note = f"{spec['label']}: Yahoo and Stooq differ by {diff:.2f}% - check manually"
    if df is None:
        return None, None, f"{spec['label']}: no price source reachable"
    age = (datetime.now() - df.index[-1].to_pydatetime()).days
    if age > MAX_STALE_DAYS:
        return None, src, f"{spec['label']}: latest bar is {age} days old - level unconfirmed"
    return df, src, note


def analyse(df) -> dict:
    c = df["Close"]
    price, prev = float(c.iloc[-1]), float(c.iloc[-2])
    sma20, sma50 = float(c.rolling(20).mean().iloc[-1]), float(c.rolling(50).mean().iloc[-1])
    chg1 = (price / prev - 1) * 100
    chg5 = (price / float(c.iloc[-6]) - 1) * 100
    rng_pct = ((df["High"] - df["Low"]) / df["Close"]).rolling(14).mean()
    vol_ratio = float(rng_pct.iloc[-1] / rng_pct.tail(120).median()) if rng_pct.tail(120).median() else 1.0

    score = 0
    score += 1 if price > sma20 else -1
    score += 1 if sma20 > sma50 else -1
    score += 1 if chg5 > 0.3 else (-1 if chg5 < -0.3 else 0)

    higher = c[c > price * 1.003]
    if higher.empty:
        months = (c.index[-1] - c.index[0]).days / 30.4
    else:
        months = (c.index[-1] - higher.index[-1]).days / 30.4
    return {"price": price, "chg1": chg1, "chg5": chg5, "sma20": sma20, "sma50": sma50,
            "score": score, "vol_ratio": vol_ratio, "months_high": months,
            "above20": price > sma20, "above50": price > sma50}


# --------------------------------------------------------------------------- #
# News & themes
# --------------------------------------------------------------------------- #
DEMO_HEADLINES = [
    "Euro slips as French fiscal worries weigh, dollar firm ahead of US CPI",
    "Yen weak near 158 as traders weigh Japan intervention risk, Katayama warns",
    "Oil steady as Houthi attacks on Saudi infrastructure keep Hormuz risk elevated",
    "Russia partially lifts diesel export limits, adding supply to the market",
    "Fed hike bets build as yields stay elevated; Powell successors hawkish",
    "Gold eases as stronger dollar caps safe-haven demand amid Iran tensions",
]


def fetch_headlines(demo=False) -> list[str]:
    if demo:
        return DEMO_HEADLINES
    try:
        import feedparser
    except ImportError:
        log.warning("feedparser not installed - no headlines")
        return []
    out, cutoff = [], time.time() - NEWS_MAX_AGE_H * 3600
    for url in NEWS_FEEDS:
        try:
            r = requests.get(url, headers=HTTP_HEADERS, timeout=20)
            feed = feedparser.parse(r.content)
            for e in feed.entries[:60]:
                ts = e.get("published_parsed") or e.get("updated_parsed")
                if ts and time.mktime(ts) < cutoff:
                    continue
                title = re.sub(r"\s+", " ", e.get("title", "")).strip()
                if title:
                    out.append(title)
        except Exception as exc:
            log.warning("Feed failed %s: %s", url, exc)
    return list(dict.fromkeys(out))


GEO_RE = re.compile(r"iran|hormuz|houthi|missile|ukrain|russia|israel|gaza|middle east|sanction|"
                    r"ceasefire|drone|strait|\bwar\b|geopolit", re.I)
SUPPLY_UP_RE = re.compile(r"ceasefire|lifts?|lifted|resum|restart|increase output|raise output|surplus|"
                          r"glut|flows (rise|recover|above)|reopen|extra supply|additional supply", re.I)
MIDEAST_RE = re.compile(r"houthi|hormuz|saudi|iran|middle east|gulf|strait|tanker|red sea", re.I)
HAWK_RE = re.compile(r"hike|hawkish|raise rates|tighten|higher for longer|rate increase", re.I)
DOVE_RE = re.compile(r"rate cut|cuts? rates|dovish|easing|lower rates|weak(er)? (jobs|data)|slowdown", re.I)

CCY_TERMS = {
    "USD": r"\bdollar\b|\bfed\b|fomc|powell|warsh|treasur|us (cpi|inflation|jobs|payroll)",
    "EUR": r"\beuro\b|\becb\b|eurozone|euro zone|french|france|german|lagarde",
    "GBP": r"sterling|\bpound\b|\bboe\b|\bgilt|bailey|\buk\b",
    "JPY": r"\byen\b|\bboj\b|japan|katayama|ueda|takaichi",
    "CHF": r"franc|\bsnb\b|swiss",
    "CAD": r"loonie|canad|\bboc\b|macklem",
    "AUD": r"aussie|australia|\brba\b",
    "NZD": r"kiwi|new zealand|\brbnz\b",
}
CCY_THEMES = {
    "USD": [(r"geopolit|iran|hormuz|houthi|war\b|missile|ukrain|tension", "geopolitical uncertainty"),
            (r"hike|hawkish|yield|rate expectations|higher for longer", "elevated interest-rate expectations"),
            (r"weak (jobs|data)|dovish|cut", "softer US data and rate-cut bets")],
    "EUR": [(r"french|france|le pen|\boat\b", "French fiscal concerns"),
            (r"ecb.*(hike|hawkish)|ecb.*raise", "ECB tightening expectations"),
            (r"energy", "energy-price pressure on the eurozone"),
            (r"german.*(inflation|cpi)", "German inflation data")],
    "GBP": [(r"budget|gilt|fiscal", "UK fiscal concerns"),
            (r"boe.*(hike|hawkish)|bailey", "BoE rate expectations"),
            (r"uk (gdp|inflation|cpi)", "UK data")],
    "JPY": [(r"intervention|katayama|rate check|ministry of finance|jawbon", "intervention risk"),
            (r"boj.*(hike|raise|normali)|ueda", "BoJ tightening bets"),
            (r"yield|carry", "wide US-Japan rate gap")],
    "CHF": [(r"snb|intervention|negative rate", "SNB policy"), (r"safe.haven", "safe-haven flows")],
    "CAD": [(r"oil|crude", "oil-price moves"), (r"boc|macklem", "BoC policy outlook")],
    "AUD": [(r"rba", "RBA policy outlook"), (r"china|iron ore|copper", "China demand outlook")],
    "NZD": [(r"rbnz", "RBNZ policy outlook"), (r"china|dairy", "China/dairy demand")],
}


def detect_themes(headlines: list[str]) -> dict:
    """Returns per-currency top theme phrase, net hawkish/dovish sentiment, and global flags."""
    themes, sentiment = {}, {}
    for ccy, term in CCY_TERMS.items():
        rel = [h for h in headlines if re.search(term, h, re.I)]
        counts = {}
        for h in rel:
            for rx, phrase in CCY_THEMES.get(ccy, []):
                if re.search(rx, h, re.I):
                    counts[phrase] = counts.get(phrase, 0) + 1
        if ccy == "USD":  # USD themes often appear in non-USD-labelled headlines (Iran, hikes)
            for h in headlines:
                for rx, phrase in CCY_THEMES["USD"]:
                    if re.search(rx, h, re.I):
                        counts[phrase] = counts.get(phrase, 0) + 1
        ranked = sorted(counts.items(), key=lambda kv: -kv[1])
        themes[ccy] = [p for p, _ in ranked[:2]]
        net = sum(1 for h in rel if HAWK_RE.search(h)) - sum(1 for h in rel if DOVE_RE.search(h))
        sentiment[ccy] = 1 if net >= 2 else (-1 if net <= -2 else 0)
    return {
        "themes": themes,
        "sentiment": sentiment,
        "geo": sum(1 for h in headlines if GEO_RE.search(h)),
        "mideast": any(MIDEAST_RE.search(h) for h in headlines),
        "supply_up": any(SUPPLY_UP_RE.search(h) and re.search(r"oil|crude|diesel|opec|brent|supply", h, re.I)
                         for h in headlines),
        "jpy_caution": "intervention risk" in themes.get("JPY", []),
    }


# --------------------------------------------------------------------------- #
# Economic calendar
# --------------------------------------------------------------------------- #
DEMO_EVENTS = [
    {"title": "German Final CPI m/m", "country": "EUR", "impact": "High", "offset": 0, "hour": 9},
    {"title": "Existing Home Sales", "country": "USD", "impact": "Medium", "offset": 0, "hour": 15},
    {"title": "ADP Weekly Employment Change", "country": "USD", "impact": "Medium", "offset": 0, "hour": 14},
    {"title": "CPI m/m", "country": "USD", "impact": "High", "offset": 1, "hour": 13},
]
PRIORITY_RE = re.compile(r"cpi|inflation|non-?farm|payroll|employment|adp|retail sales|gdp|home sales|"
                         r"rate (decision|statement)|policy rate|fomc|opec|pmi|ppi", re.I)
IMPACT_RANK = {"High": 3, "Medium": 2, "Low": 1, "Holiday": 0}


def fetch_calendar(now: datetime, demo=False) -> list[dict]:
    tz = now.tzinfo
    if demo:
        out = []
        for e in DEMO_EVENTS:
            when = (now + timedelta(days=e["offset"])).replace(hour=e["hour"], minute=0, second=0)
            out.append({**e, "when": when})
        return out
    CACHE_DIR.mkdir(exist_ok=True)
    events = []
    for i, url in enumerate(CALENDAR_URLS):
        cache = CACHE_DIR / f"calendar_{i}.json"
        data = None
        if cache.exists() and time.time() - cache.stat().st_mtime < 3600:
            data = json.loads(cache.read_text())
        else:
            try:
                r = requests.get(url, headers=HTTP_HEADERS, timeout=20)
                r.raise_for_status()
                data = r.json()
                cache.write_text(json.dumps(data))
            except Exception as exc:
                log.warning("Calendar %s failed: %s", url, exc)
                if cache.exists():
                    data = json.loads(cache.read_text())
        for e in data or []:
            try:
                when = datetime.fromisoformat(e["date"]).astimezone(tz)
            except Exception:
                continue
            events.append({"title": e.get("title", ""), "country": e.get("country", ""),
                           "impact": e.get("impact", "Low"), "when": when})
    return events


def load_extra_events(path: Path, day) -> list[dict]:
    if not path.exists():
        return []
    try:
        items = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        log.warning("extra_events.json unreadable: %s", exc)
        return []
    return [i for i in items if i.get("date") == day.isoformat()]


def pretty_event(title: str, ccy: str) -> tuple[str, str]:
    t = re.sub(r"\b(m/m|y/y|q/q|Prelim(inary)?|Final|Flash)\b", "", title, flags=re.I)
    t = re.sub(r"\s+", " ", t).strip()
    flag = CCY_FLAG.get(ccy, "🌐")
    for prefix, f in (("German", "🇩🇪"), ("French", "🇫🇷"), ("Italian", "🇮🇹"), ("Spanish", "🇪🇸")):
        if t.startswith(prefix):
            flag = f
    if re.search(r"ADP Weekly", t, re.I):
        return "📊", "Weekly ADP Employment Report"
    if ccy == "USD" and not re.match(r"(US|Fed|FOMC|ADP|Federal|Weekly)", t):
        t = "US " + t
    if t in ("US CPI", "US Core CPI"):
        t += " Inflation"
    if t == "US Non-Farm Employment Change":
        t = "US Non-Farm Payrolls"
    return flag, t


def select_events(events, day, tracked: set[str], limit: int) -> list[tuple[str, str, str]]:
    picked = {}
    for e in events:
        if e["when"].date() != day or e["country"] not in tracked:
            continue
        pri = bool(PRIORITY_RE.search(e["title"]))
        if e["impact"] == "High" or (e["impact"] == "Medium" and pri):
            flag, name = pretty_event(e["title"], e["country"])
            key = name.lower()
            rank = IMPACT_RANK.get(e["impact"], 0) * 2 + (1 if pri else 0)
            if key not in picked or rank > picked[key][0]:
                picked[key] = (rank, e["when"], flag, name, e["country"])
    ordered = sorted(picked.values(), key=lambda x: (-x[0], x[1]))[:limit]
    return [(f, n, c) for _, _, f, n, c in sorted(ordered, key=lambda x: x[1])]


# --------------------------------------------------------------------------- #
# Bias engine & wording
# --------------------------------------------------------------------------- #
def bias_label(direction: str, caution=False) -> str:
    return {"BULLISH": "BULLISH BIAS 📈" if caution else "BULLISH 📈",
            "BEARISH": "BEARISH BIAS 📉" if caution else "BEARISH 📉",
            "NEUTRAL": "NEUTRAL ➖", "VOLATILE": "VOLATILE ⚡"}[direction]


def direction_from_score(score: int) -> str:
    return "BULLISH" if score >= 2 else ("BEARISH" if score <= -2 else "NEUTRAL")


def art(n: int) -> str:
    return "an" if str(n).startswith(("8", "11", "18")) else "a"


def fmt_price(p: float, dp: int) -> str:
    return f"{p:,.{dp}f}"


def usd_comment(a: dict, direction: str, th: dict) -> str:
    m = int(round(a["months_high"]))
    reasons = th["themes"].get("USD", [])
    because = f" amid {' and '.join(reasons)}" if reasons else ""
    if direction == "BULLISH" and m >= 3:
        return f"The US Dollar remains near {art(m)} {m}-month high{because}."
    if direction == "BULLISH":
        return f"The US Dollar is firming on the DXY (+{a['chg5']:.1f}% over 5 days){because}."
    if direction == "BEARISH":
        return f"The US Dollar is under pressure on the DXY ({a['chg5']:+.1f}% over 5 days){because}."
    return f"The US Dollar is range-bound on the DXY{because}."


def fx_comment(spec: dict, a: dict, direction: str, usd_dir: str, th: dict) -> str:
    base, quote = spec["base"], spec["quote"]
    themes = th["themes"]
    price_txt = f"Around {fmt_price(a['price'], spec['dp'])}."
    if quote == "USD":
        theme = themes.get(base, [None])[0] if themes.get(base) else None
        nm = CCY_NAME[base]
        if direction == "BEARISH" and usd_dir == "BULLISH":
            body = f"{theme[0].upper() + theme[1:]} and strong USD continue to pressure the {nm}." if theme \
                else "Dollar strength keeps the pair under pressure."
        elif direction == "BULLISH" and usd_dir == "BEARISH":
            body = f"{theme[0].upper() + theme[1:]} and a softer USD support the {nm}." if theme \
                else "Dollar weakness supports the pair."
        elif direction == "NEUTRAL":
            body = "Mixed signals; price is range-bound while markets await the next catalyst."
        else:
            body = (f"{nm[0].upper() + nm[1:]} strength ({theme}) is offsetting broader USD moves." if theme
                    else f"{nm[0].upper() + nm[1:]} is moving against the broader USD trend.")
    elif base == "USD":
        theme = themes.get(quote, [None])[0] if themes.get(quote) else None
        if direction == "BULLISH" and usd_dir == "BULLISH":
            body = "USD strength supports the pair"
            body += (f", but Japanese {theme} remains high." if (quote == "JPY" and th["jpy_caution"])
                     else (f", while {theme} adds to {CCY_NAME[quote]} weakness." if theme else "."))
        elif direction == "BEARISH" and usd_dir == "BEARISH":
            body = "USD weakness keeps the pair under pressure."
        elif direction == "NEUTRAL":
            body = "Mixed signals; price is range-bound while markets await the next catalyst."
        else:
            body = f"{CCY_NAME[quote][0].upper() + CCY_NAME[quote][1:]} is moving against the broader USD trend."
            if quote == "JPY" and th["jpy_caution"]:
                body += " Japanese intervention risk remains high."
    else:  # crosses: data-driven wording
        pos = "above" if a["above20"] else "below"
        body = (f"{base} is {'outperforming' if direction == 'BULLISH' else 'lagging'} {quote}: price is {pos} "
                f"its 20-day average ({a['chg5']:+.1f}% over 5 days)." if direction != "NEUTRAL"
                else "Mixed signals; price is range-bound while markets await the next catalyst.")
        if "JPY" in (base, quote) and th["jpy_caution"]:
            body += " Japanese intervention risk remains high."
    return f"{price_txt} {body}"


def gold_comment(a: dict, usd_dir: str, th: dict) -> str:
    p = int(round(a["price"] / 5.0) * 5)
    move = " after recovering slightly" if a["chg1"] > 0.15 else (" after slipping slightly" if a["chg1"] < -0.15 else "")
    first = f"Gold is around ${p:,}{move}."
    usd_part = {"BULLISH": "A strong dollar limits upside",
                "BEARISH": "A weaker dollar supports prices"}.get(usd_dir, "The dollar is a neutral factor")
    geo_part = ", while geopolitical uncertainty supports safe-haven demand." if th["geo"] >= 2 else "."
    return f"{first} {usd_part}{geo_part}"


def oil_comment(a: dict, th: dict) -> str:
    lo = int(math.floor(a["price"]))
    first = f"Brent crude is around ${lo}–${lo + 1}."
    if th["mideast"] and th["supply_up"]:
        return f"{first} Middle East supply risks remain important, but expectations of additional supply are weighing on prices."
    if th["mideast"]:
        return f"{first} Middle East supply risks remain the main support for prices."
    if th["supply_up"]:
        return f"{first} Expectations of additional supply are weighing on prices."
    return f"{first} Price is {a['chg5']:+.1f}% over 5 days with no dominant headline driver."


def btc_comment(a: dict, usd_dir: str) -> str:
    p = int(round(a["price"] / 100.0) * 100)
    pos = "above" if a["above20"] else "below"
    first = f"Bitcoin is around ${p:,}. Price is {pos} its 20-day average ({a['chg5']:+.1f}% over 5 days)."
    usd_part = {"BULLISH": "A stronger dollar adds pressure on risk assets.",
                "BEARISH": "A weaker dollar supports risk appetite."}.get(usd_dir, "The dollar is a neutral factor.")
    return f"{first} {usd_part}"


def index_comment(spec: dict, a: dict, th: dict, d: str = "NEUTRAL") -> str:
    step = spec["step"]
    p = int(round(a["price"] / step) * step)
    pos = "above" if a["above20"] else "below"
    name = spec["label"].split(" (")[0]
    first = f"{name} is around {p:,}. Price is {pos} its 20-day average ({a['chg5']:+.1f}% over 5 days)."
    if th["geo"] >= 3:
        if d == "BULLISH":
            return f"{first} Buyers are holding up despite geopolitical tension."
        return f"{first} Geopolitical tension is a headwind for risk appetite."
    return first


def commodity_direction(a: dict, usd_dir: str | None = None, inverse_usd: bool = False) -> str:
    """VOLATILE when trend is weak, volatility is elevated, or the trend fights the USD driver."""
    if a["vol_ratio"] >= 1.2 or abs(a["score"]) < 3:
        return "VOLATILE"
    d = "BULLISH" if a["score"] > 0 else "BEARISH"
    if inverse_usd and usd_dir in ("BULLISH", "BEARISH") and d == usd_dir:
        return "VOLATILE"      # e.g. gold rising into a strong dollar: conflicting drivers
    return d


def fetch_all(keys: list[str], demo=False, verify=False) -> dict:
    """Fetch and analyse every instrument in parallel."""
    def work(k):
        spec = make_spec(k)
        try:
            df, src, note = get_history(spec, demo, verify)
            return k, (spec, analyse(df) if df is not None else None, src), note
        except Exception as exc:                      # one bad instrument must not kill the report
            log.warning("%s failed: %s", k, exc)
            return k, (spec, None, None), f"{spec['label']}: data error ({type(exc).__name__}) - level unconfirmed"
    out, notes = {}, []
    with ThreadPoolExecutor(max_workers=8) as ex:
        for k, item, note in ex.map(work, keys):
            out[k] = item
            if note:
                notes.append(note)
    return out, notes


def currency_strength(data: dict) -> dict | None:
    """Average 5-day % move of each currency across every pair it appears in."""
    acc = {c: [] for c in CCY_FLAG}
    n = 0
    for k in ALL28:
        item = data.get(k)
        if not item or item[1] is None:
            continue
        a, base, quote = item[1], k[:3], k[3:]
        acc[base].append(a["chg5"])
        acc[quote].append(-a["chg5"])
        n += 1
    if n < 20:
        return None
    return dict(sorted(((c, sum(v) / len(v)) for c, v in acc.items() if v), key=lambda kv: -kv[1]))


def strength_block(st: dict) -> list[str]:
    ranked = list(st.items())
    lines = ["💪 CURRENCY STRENGTH (5-day)"]
    for i, (c, v) in enumerate(ranked):
        tag = "  ← strongest" if i == 0 else ("  ← weakest" if i == len(ranked) - 1 else "")
        lines.append(f"{CCY_FLAG[c]} {c} {v:+.2f}%{tag}")
    best, worst = ranked[0][0], ranked[-1][0]
    if f"{best}{worst}" in ALL28:
        idea = f"{best}/{worst} bullish bias"
    elif f"{worst}{best}" in ALL28:
        idea = f"{worst}/{best} bearish bias"
    else:
        idea = "no direct pair"
    lines.append(f"Strongest vs weakest: {best} vs {worst} → {idea}")
    return lines


def safe_haven_block(data: dict, strength: dict | None, geo: int) -> list[str] | None:
    """Gold, silver, JPY and CHF vs the risk currencies (AUD, NZD, CAD) -> risk-on / risk-off read."""
    def chg(k):
        item = data.get(k)
        return item[1]["chg5"] if item and item[1] else None
    gold, silver = chg("XAUUSD"), chg("XAGUSD")
    if strength:
        jpy, chf = strength.get("JPY"), strength.get("CHF")
        risk_vals = [strength[c] for c in ("AUD", "NZD", "CAD") if c in strength]
    else:
        j, f = chg("USDJPY"), chg("USDCHF")
        jpy, chf = (-j if j is not None else None), (-f if f is not None else None)
        risk_vals = []
        for k, sign in (("AUDUSD", 1), ("NZDUSD", 1), ("USDCAD", -1)):
            v = chg(k)
            if v is not None:
                risk_vals.append(sign * v)
    havens = {"Gold": gold, "Silver": silver, "JPY": jpy, "CHF": chf}
    havens = {k: v for k, v in havens.items() if v is not None}
    if len(havens) < 2 or not risk_vals:
        return ["🛡️ SAFE-HAVEN WATCH (5-day)",
                "Level unconfirmed - not enough price data today to judge safe-haven flows."]
    h_avg = sum(havens.values()) / len(havens)
    r_avg = sum(risk_vals) / len(risk_vals)
    gap = h_avg - r_avg
    if gap > 0.3 or (geo >= 3 and gap > 0.1):
        mood = "RISK-OFF 🛡️ (money moving into safe havens)"
    elif gap < -0.3:
        mood = "RISK-ON 🚀 (money leaving safe havens)"
    else:
        mood = "MIXED ⚖️ (no clear flight to safety)"
    icon = {"Gold": "💎", "Silver": "🥈", "JPY": "🇯🇵", "CHF": "🇨🇭"}
    lead = max(havens, key=havens.get)
    def haven_bias(v: float) -> str:
        return "BULLISH 📈" if v > 0.3 else ("BEARISH 📉" if v < -0.3 else "NEUTRAL ➖")
    lines = ["🛡️ SAFE-HAVEN WATCH (5-day)", f"Market mood: {mood}"]
    for name, v in sorted(havens.items(), key=lambda kv: -kv[1]):
        lines.append(f"{icon[name]} {name} — {haven_bias(v)}  ({v:+.2f}%)"
                     + ("  ← leading haven" if name == lead else ""))
    lines.append(f"Overall safe-haven bias — {haven_bias(h_avg)}")
    lines.append(f"Havens avg {h_avg:+.2f}% vs risk currencies (AUD/NZD/CAD) {r_avg:+.2f}%")
    return lines


# --------------------------------------------------------------------------- #
# Report assembly
# --------------------------------------------------------------------------- #
def build_report(keys: list[str], demo=False, verify=False, extra_path="extra_events.json",
                 use_llm=False) -> str:
    now = datetime.now(ZoneInfo(TIMEZONE))
    notes: list[str] = []
    headlines = fetch_headlines(demo)
    th = detect_themes(headlines)
    log.info("%d headlines analysed", len(headlines))

    # --- data
    wanted = list(dict.fromkeys(["DXY"] + keys + ALL28 + ["XAUUSD", "XAGUSD"]))
    data, fetch_notes = fetch_all(wanted, demo, verify)
    notes += [n for n in fetch_notes if not any(n.startswith(make_spec(k)["label"]) for k in ALL28 + ["XAGUSD"] if k not in keys)]
    strength = currency_strength(data)
    if strength is None and not demo:
        notes.append("Currency strength unavailable (too few pairs fetched)")

    # --- USD
    dxy_spec, dxy, _ = data["DXY"]
    if dxy:
        dxy_score = dxy["score"] + th["sentiment"].get("USD", 0)
        usd_dir = direction_from_score(dxy_score)
        sections = [("💵", "USD", bias_label(usd_dir), usd_comment(dxy, usd_dir, th))]
    else:
        usd_dir = "NEUTRAL"
        sections = [("💵", "USD", bias_label("NEUTRAL"), "DXY level unconfirmed.")]

    # --- instruments
    for k in keys:
        spec, a, _ = data[k]
        if a is None:
            sections.append((spec["flag"], spec["label"], bias_label("NEUTRAL"), "Level unconfirmed."))
            continue
        if spec["kind"] == "metal":
            d = commodity_direction(a, usd_dir, inverse_usd=True)
            sections.append((spec["flag"], spec["label"], bias_label(d), gold_comment(a, usd_dir, th)))
        elif spec["kind"] == "stock_index":
            d = commodity_direction(a)
            sections.append((spec["flag"], spec["label"], bias_label(d), index_comment(spec, a, th, d)))
        elif spec["kind"] == "crypto":
            d = commodity_direction(a)
            sections.append((spec["flag"], spec["label"], bias_label(d), btc_comment(a, usd_dir)))
        elif spec["kind"] == "energy":
            d = commodity_direction(a)
            sections.append((spec["flag"], spec["label"], bias_label(d), oil_comment(a, th)))
        else:
            adj = th["sentiment"].get(spec["base"], 0) - th["sentiment"].get(spec["quote"], 0)
            d = direction_from_score(a["score"] + adj)
            caution = d in ("BULLISH", "BEARISH") and th["jpy_caution"] and "JPY" in (spec["base"], spec["quote"]) \
                and ((spec["quote"] == "JPY" and d == "BULLISH") or (spec["base"] == "JPY" and d == "BEARISH"))
            sections.append((spec["flag"], spec["label"], bias_label(d, caution),
                             fx_comment(spec, a, d, usd_dir, th)))

    # --- optional LLM polish
    if use_llm:
        sections = llm_polish(sections, headlines)

    # --- calendar
    tracked = set(CCY_FLAG)
    events = fetch_calendar(now, demo)
    today_ev = select_events(events, now.date(), tracked, 6)
    tomorrow = now.date() + timedelta(days=1)
    tomorrow_ev = select_events(events, tomorrow, tracked, 2)
    extras = load_extra_events(Path(extra_path), now.date())
    focus = [f"{e.get('emoji', '🏦')} {e['title']}" for e in extras]
    focus += [f"{f} {n}" for f, n, _ in today_ev]
    if th["geo"] >= 2:
        focus.append("🌍 Geopolitical developments")
    if not events and not demo:
        notes.append("Economic calendar unreachable - key events may be missing")
    if not focus:
        focus = ["📭 No major scheduled events today - watch headline risk"]

    if tomorrow_ev:
        tmr = []
        for f, n, ccy in tomorrow_ev:
            extra = "the dollar and gold" if ccy == "USD" else CCY_IMPACT_WORDS.get(ccy, "the market")
            tmr.append(f"{f} {n} — a key potential market mover for {extra}.")
    else:
        tmr = ["📭 No major scheduled events — watch headline risk."]

    theme_line = {"BULLISH": "USD strength remains the main market theme.",
                  "BEARISH": "USD weakness remains the main market theme."}.get(
        usd_dir, "No dominant market theme - the dollar is range-bound.")

    # --- render
    lines = ["🔥 FOREX MARKET UPDATE",
             f"📅 {now.strftime('%A').upper()} — {now.day:02d} {now.strftime('%B').upper()} {now.year}", ""]
    for emoji, label, bias, text in sections:
        lines += [f"{emoji} {label} — {bias}", text, ""]
    if strength:
        lines += [*strength_block(strength), ""]
    haven = safe_haven_block(data, strength, th["geo"])
    if haven:
        lines += [*haven, ""]
    lines += ["🚨 TODAY'S KEY FOCUS", *focus, "",
              "📅 IMPORTANT TOMORROW", *tmr, "",
              "📌 TRADING TIP", f"⚠️ {theme_line}",
              "Wait for price confirmation, use a proper stop loss, and avoid over-leverage."]
    if notes:
        lines += ["", "ℹ️ Data note: " + "; ".join(notes)]
    if demo:
        lines += ["", "ℹ️ DEMO MODE: synthetic data, not for trading."]
    return "\n".join(lines)


def llm_polish(sections, headlines):
    """Optional: let Claude rewrite commentary only. Prices/biases stay untouched."""
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key:
        log.warning("--llm requested but ANTHROPIC_API_KEY not set; skipping")
        return sections
    try:
        import anthropic
        client = anthropic.Anthropic(api_key=key)
        payload = [{"label": s[1], "bias": s[2], "draft": s[3]} for s in sections]
        prompt = (
            "You are a forex fundamental analyst. Rewrite each 'draft' as 1-2 crisp sentences (max 30 words). "
            "Rules: keep every number exactly as written; keep the bias consistent; for pair drafts that start "
            "with 'Around <price>.' keep that opener; use only facts from the draft or the headlines; do not add "
            "new numbers or events. Return ONLY a JSON list of strings in the same order.\n\n"
            f"DRAFTS:\n{json.dumps(payload, ensure_ascii=False)}\n\nHEADLINES:\n" + "\n".join(headlines[:40]))
        msg = client.messages.create(model=os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5"),
                                     max_tokens=1500, messages=[{"role": "user", "content": prompt}])
        text = msg.content[0].text
        new = json.loads(text[text.index("["): text.rindex("]") + 1])
        if len(new) != len(sections):
            raise ValueError("length mismatch")
        # safety: reject rewrites that change any digit sequence
        out = []
        for s, t in zip(sections, new):
            same = re.findall(r"\d[\d,\.]*", s[3]) == re.findall(r"\d[\d,\.]*", t)
            out.append((s[0], s[1], s[2], t if same else s[3]))
        return out
    except Exception as exc:
        log.warning("LLM polish failed (%s) - using rule-based text", exc)
        return sections


# --------------------------------------------------------------------------- #
# Delivery
# --------------------------------------------------------------------------- #
def send_telegram(text: str):
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        log.error("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
        return
    chunks, cur = [], ""
    for block in text.split("\n\n"):
        if len(cur) + len(block) + 2 > 3800:
            chunks.append(cur)
            cur = ""
        cur += block + "\n\n"
    chunks.append(cur)
    for ch in chunks:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": chat, "text": ch.strip()}, timeout=20)
        if not r.ok:
            log.error("Telegram error %s: %s", r.status_code, r.text[:200])


def disable_quickedit():
    """Windows console: stop click-to-select mode from swallowing the Enter key / freezing output."""
    if os.name != "nt":
        return
    try:
        import ctypes
        k = ctypes.windll.kernel32
        h = k.GetStdHandle(-10)                      # STD_INPUT_HANDLE
        mode = ctypes.c_uint32()
        if k.GetConsoleMode(h, ctypes.byref(mode)):
            k.SetConsoleMode(h, (mode.value | 0x0080) & ~0x0040)   # EXTENDED_FLAGS on, QUICK_EDIT off
    except Exception:
        pass


def setup_telegram():
    """Guided one-time setup: saves TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID to .env and sends a test."""
    print("\n=== Telegram setup (2 minutes) ===")
    print("TIP: do NOT left-click inside this window. If it freezes (title starts with 'Select'), press Esc.")
    print("1) In Telegram open @BotFather, send /newbot, follow the steps, copy the TOKEN it gives you.")
    token = input("2) Paste the token here: ").strip().strip('"').strip("'")
    if token.lower().startswith("bot") and ":" in token:
        token = token[3:]
    if not re.fullmatch(r"\d{6,}:[A-Za-z0-9_-]{30,}", token):
        sys.exit("That does not look like a bot token.\n"
                 "A real token looks like  123456789:AAHxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx  (digits, a colon, then letters).\n"
                 "It is only given by @BotFather after /newbot succeeds. Not your phone number, username or bot link.\n"
                 "If BotFather refused to create a bot, see README: ask @SpamBot for an appeal, wait, or have a trusted person create the bot.")
    disable_quickedit()          # token is pasted; from here clicks must not freeze the window
    print("\n3) Now switch to the TELEGRAM app (not this window):")
    print("   - open your new bot's chat")
    print("   - tap the START button at the bottom (or send the word  hello  as a message)")
    print("   - wait until you see your message in the chat, then come back here.")
    print("   (To return here, click this window's icon on the taskbar. If nothing happens, press Enter twice.)")
    input("   Back here? Press Enter to continue...")
    print("\nChecking Telegram for your message (up to 30 seconds)...", flush=True)
    chat = None
    for attempt in range(1, 11):
        try:
            r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=20).json()
        except Exception as exc:
            sys.exit(f"Could not reach Telegram: {exc}\nCheck your internet connection and run setup again.")
        if not r.get("ok"):
            sys.exit(f"Telegram rejected the token: {r.get('description')}\n"
                     "Copy the token again from the @BotFather message, with no spaces, and paste it whole.")
        for u in reversed(r.get("result", [])):
            for key in ("message", "channel_post", "my_chat_member", "edited_message"):
                cid = (u.get(key) or {}).get("chat", {}).get("id")
                if cid:
                    chat = cid
                    break
            if chat:
                break
        if chat:
            break
        print(f"  ...nothing yet (try {attempt}/10)", flush=True)
        time.sleep(3)
    if not chat:
        print("\nNo message found. Common reasons: you did not tap START in the bot's chat, or you opened a")
        print("different bot. You can also type your chat ID by hand (get it from the bot @userinfobot).")
        manual = input("Chat ID (or press Enter to stop): ").strip()
        if not re.fullmatch(r"-?\d+|@\w+", manual):
            sys.exit("Stopped. Tap START in your bot's chat, then run setup again.")
        chat = manual
    print(f"Found chat: {chat}", flush=True)
    lines = [f"TELEGRAM_BOT_TOKEN={token}", f"TELEGRAM_CHAT_ID={chat}", f"TIMEZONE={TIMEZONE}"]
    Path(".env").write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"] = token, str(chat)
    print("Sending a test message...", flush=True)
    send_telegram("✅ FFA Bot connected. Your daily FOREX MARKET UPDATE will arrive here.")
    print("\nDONE. Check Telegram for the test message. Settings saved to .env.")
    print("From now on just run the bot (menu option 1) and the report goes to Telegram.")


def doctor():
    """Step-by-step self test: shows exactly which part of the Telegram connection fails."""
    print("=== FFA Bot self-test ===")
    print(f"1) Python {sys.version.split()[0]} ... OK")
    for mod in REQUIRED:
        print(f"2) package {mod:<11}", "OK" if importlib.util.find_spec(mod) else "MISSING (run: py -m pip install " + REQUIRED[mod] + ")")
    env = Path(".env")
    print("3) .env file:", "found" if env.exists() else "NOT FOUND (run setup first)")
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token:
        print("   No token saved. Run:  python ffa_bot.py --setup")
        return
    try:
        r = requests.get(f"https://api.telegram.org/bot{token}/getMe", timeout=15).json()
    except Exception as exc:
        print(f"4) Reaching Telegram ... FAILED: {exc}\n   Check your internet / VPN / firewall.")
        return
    if r.get("ok"):
        print(f"4) Token valid. Your bot is @{r['result'].get('username')}")
    else:
        print(f"4) Token INVALID: {r.get('description')}. Copy it again from @BotFather.")
        return
    if not chat:
        print("5) No chat ID saved. Open your bot in Telegram, tap START, then run:  python ffa_bot.py --setup")
        return
    print(f"5) Chat ID saved: {chat}. Sending a test message...")
    p = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      json={"chat_id": chat, "text": "✅ FFA Bot self-test message"}, timeout=15)
    print("6) Test message:", "SENT, check Telegram" if p.ok else f"FAILED {p.status_code}: {p.text[:150]}")


def telegram_configured() -> bool:
    return bool(os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID"))


def run_once(args):
    report = build_report(resolve_pairs(args.pairs), demo=args.demo, verify=args.verify,
                          extra_path=args.extra, use_llm=args.llm)
    try:                                              # always keep a UTF-8 copy Notepad can open
        Path("last_report.txt").write_text(report, encoding="utf-8-sig")
    except Exception as exc:
        log.warning("could not write last_report.txt: %s", exc)
    try:
        print(report)
    except Exception:
        print(report.encode("ascii", "replace").decode())
    if args.save:
        out = Path("reports")
        out.mkdir(exist_ok=True)
        stamp = datetime.now(ZoneInfo(TIMEZONE)).strftime("%Y-%m-%d")
        (out / f"ffa_{stamp}.txt").write_text(report, encoding="utf-8-sig")
    if (args.telegram or telegram_configured()) and not args.no_telegram and not args.demo:
        send_telegram(report)
        print("\n[sent to Telegram]")


def daemon(args):
    hh, mm = map(int, args.at.split(":"))
    tz = ZoneInfo(TIMEZONE)
    while True:
        now = datetime.now(tz)
        nxt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(days=1)
        while nxt.weekday() >= 5:          # skip Sat/Sun
            nxt += timedelta(days=1)
        log.info("Next run at %s", nxt)
        time.sleep(max(1, (nxt - datetime.now(tz)).total_seconds()))
        try:
            run_once(args)
        except Exception:
            log.exception("Run failed")


def main():
    ap = argparse.ArgumentParser(description="Forex Fundamental Analysis robot")
    ap.add_argument("--pairs", default="default",
                    help="default | majors | all | comma list e.g. EURUSD,GBPJPY,XAUUSD,BRENT,BTCUSD,US500,NAS100")
    ap.add_argument("--setup", action="store_true", help="connect Telegram (one-time guided setup)")
    ap.add_argument("--doctor", action="store_true", help="self-test: checks packages, token, chat and sends a test message")
    ap.add_argument("--telegram", action="store_true", help="send to Telegram (automatic once --setup is done)")
    ap.add_argument("--no-telegram", action="store_true", help="print only, do not send")
    ap.add_argument("--save", action="store_true", help="save to reports/ffa_YYYY-MM-DD.txt")
    ap.add_argument("--llm", action="store_true", help="polish wording with Claude (needs ANTHROPIC_API_KEY)")
    ap.add_argument("--verify", action="store_true", help="cross-check FX prices against Stooq")
    ap.add_argument("--extra", default="extra_events.json", help="manual events file")
    ap.add_argument("--daemon", action="store_true", help="run forever, once per weekday")
    ap.add_argument("--at", default="07:30", help="daemon run time HH:MM in TIMEZONE")
    ap.add_argument("--demo", action="store_true", help="offline test with synthetic data")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    load_env()
    if args.doctor:
        disable_quickedit()
        return doctor()
    if args.setup:
        return setup_telegram()
    daemon(args) if args.daemon else run_once(args)


if __name__ == "__main__":
    main()
