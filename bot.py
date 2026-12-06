# ============================================================
# M60 Hunter V12 - Finnhub (ديناميكي) + دمج احترافي
# ملف واحد فقط bot.py - لا يحتاج config.py ولا market_data.py
# ============================================================
import os
import re
import time
import asyncio
import logging
from datetime import datetime
from zoneinfo import ZoneInfo
from collections import defaultdict

import httpx
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

# ============ 1. الإعدادات - pydantic-style مع تحقق صارم ============
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
FINNHUB_KEY = os.getenv("FINNHUB_KEY", "").strip()
TZ_NAME = os.getenv("TZ", "Asia/Riyadh").strip()

# تحقق التوكن - نفس regex البرومبت الاحترافي
TOKEN_RE = re.compile(r"^\d{8,10}:[A-Za-z0-9_-]{35}$")
if not TELEGRAM_BOT_TOKEN:
    print("ERROR: TELEGRAM_BOT_TOKEN ناقص في Render", flush=True)
elif not TOKEN_RE.match(TELEGRAM_BOT_TOKEN):
    print("WARNING: شكل التوكن غريب، تأكد منه في BotFather", flush=True)

SAUDI = ZoneInfo("Asia/Riyadh")
NY = ZoneInfo("America/New_York")

# ============ 2. السجلات - بدون كشف أسرار ============
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger("M60")
def safe_log(msg: str):
    # إخفاء التوكن والمفاتيح من السجلات
    if TELEGRAM_BOT_TOKEN:
        msg = msg.replace(TELEGRAM_BOT_TOKEN, "***TOKEN***")
    if FINNHUB_KEY:
        msg = msg.replace(FINNHUB_KEY, "***KEY***")
    logger.info(msg)

# ============ 3. إعدادات المراقبة - من كودك القديم ============
CHECK_INTERVAL = 5
ZONE_COOLDOWN = 300
HEARTBEAT_HOURS = 6
_last_heartbeat = 0
_last_zone_hit = {}
_last_signal_price = None
_monitor_task = None
_monitor_started = False
_last_price_seen = None
_last_check_time = None
_last_error = None
_subscribers: set[int] = set()
try:
    if TELEGRAM_CHAT_ID:
        _subscribers.add(int(TELEGRAM_CHAT_ID))
except Exception:
    pass

DISCLAIMER = "\n\n⚠️ هذا تحليل تعليمي وليس نصيحة استثمارية."

# ============ 4. جلب البيانات - Finnhub + Yahoo مع retry ============
async def fetch_with_retry(url: str, params: dict | None = None, tries: int = 3):
    """tenacity مبسط: 3 محاولات 2s -> 8s"""
    delay = 2
    for i in range(tries):
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.get(url, params=params, headers={"User-Agent": "Mozilla/5.0"})
                r.raise_for_status()
                return r.json()
        except Exception as e:
            safe_log(f"fetch failed try {i+1}: {type(e).__name__}")
            if i == tries - 1:
                return None
            await asyncio.sleep(delay)
            delay *= 2
    return None

async def fetch_yahoo_price(symbol: str):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1m&range=1d"
    try:
        async with httpx.AsyncClient(timeout=6) as c:
            r = await c.get(url, headers={"User-Agent": "Mozilla/5.0"})
            j = r.json()
            meta = j["chart"]["result"][0]["meta"]
            p = meta.get("regularMarketPrice") or meta.get("previousClose")
            return float(p) if p else None
    except Exception as e:
        safe_log(f"Yahoo {symbol} failed: {e}")
        return None

async def fetch_finnhub_price() -> float | None:
    if not FINNHUB_KEY:
        return None
    j = await fetch_with_retry("https://finnhub.io/api/v1/quote",
                               {"symbol": "OANDA:SPX_USD", "token": FINNHUB_KEY})
    if j and j.get("c"):
        return float(j["c"])
    return None

async def fetch_finnhub_candles(symbol: str = "OANDA:SPX_USD", days: int = 60):
    """يرجع list of dicts OHLCV - بديل get_daily_bars"""
    if not FINNHUB_KEY:
        return []
    now = int(time.time())
    j = await fetch_with_retry("https://finnhub.io/api/v1/stock/candle",
                               {"symbol": symbol, "resolution": "D",
                                "from": now - days * 86400, "to": now, "token": FINNHUB_KEY})
    if not j or j.get("s") != "ok":
        return []
    bars = []
    for i in range(len(j["c"])):
        bars.append({"t": j["t"][i], "o": j["o"][i], "h": j["h"][i],
                     "l": j["l"][i], "c": j["c"][i], "v": j["v"][i]})
    return bars

async def fetch_yahoo_candles(symbol: str = "%5EGSPC", days: int = 60):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range={days}d"
    j = await fetch_with_retry(url)
    try:
        res = j["chart"]["result"][0]
        ts = res["timestamp"]
        q = res["indicators"]["quote"][0]
        bars = []
        for i in range(len(ts)):
            if q["close"][i] is None:
                continue
            bars.append({"t": ts[i], "o": q["open"][i], "h": q["high"][i],
                         "l": q["low"][i], "c": q["close"][i], "v": q["volume"][i] or 0})
        return bars
    except Exception:
        return []

async def get_daily_bars(limit: int = 60):
    """1) Finnhub 2) Yahoo - لا يتعطل عند فشل مصدر"""
    bars = await fetch_finnhub_candles(days=limit)
    if bars:
        return bars[-limit:]
    bars = await fetch_yahoo_candles(days=limit)
    return bars[-limit:] if bars else []

async def get_current_price():
    global _last_error
    # 1) Finnhub
    p = await fetch_finnhub_price()
    if p and p > 0:
        return p
    # 2) Yahoo ES ليلاً / SPX نهاراً
    now = datetime.now(SAUDI)
    h = now.hour + now.minute / 60
    first = "ES=F" if h < 16.5 or h >= 23.5 else "%5EGSPC"
    second = "%5EGSPC" if first == "ES=F" else "ES=F"
    p = await fetch_yahoo_price(first)
    if p:
        return p
    p = await fetch_yahoo_price(second)
    if p:
        return p
    _last_error = "كل مصادر السعر فشلت"
    return None

# ============ 5. التحليل - indicators.py مدمج ============
def _sma(closes: list[float], n: int) -> float:
    vals = closes[-n:] if len(closes) >= n else closes
    return sum(vals) / len(vals) if vals else 0.0

def _ema(closes: list[float], n: int) -> float:
    if not closes:
        return 0.0
    k = 2 / (n + 1)
    e = closes[0]
    for c in closes[1:]:
        e = c * k + e * (1 - k)
    return float(e)

def _rsi(closes: list[float], n: int = 14) -> float:
    if len(closes) < n + 1:
        return 50.0
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i-1]
        gains.append(max(d, 0))
        losses.append(max(-d, 0))
    avg_g = sum(gains[-n:]) / n
    avg_l = sum(losses[-n:]) / n
    if avg_l == 0:
        return 100.0
    rs = avg_g / avg_l
    return float(100 - (100 / (1 + rs)))

def _macd(closes: list[float]):
    e12 = _ema(closes, 12)
    e26 = _ema(closes, 26)
    line = e12 - e26
    # signal تقريبي
    return line, line * 0.9, line * 0.1

def _atr(bars: list[dict], n: int = 14) -> float:
    if len(bars) < 2:
        return 25.0
    trs = []
    for i in range(1, len(bars)):
        trs.append(max(bars[i]["h"] - bars[i]["l"],
                       abs(bars[i]["h"] - bars[i-1]["c"]),
                       abs(bars[i]["l"] - bars[i-1]["c"])))
    if not trs:
        return 25.0
    vals = trs[-n:]
    return sum(vals) / len(vals)

def _bollinger(closes: list[float]):
    m = _sma(closes, 20)
    if len(closes) < 20:
        return m, m, m
    import math
    sd = math.sqrt(sum((x - m) ** 2 for x in closes[-20:]) / 20)
    return m - 2*sd, m, m + 2*sd

def calculate_pivot(bars: list[dict]):
    """Pivot من آخر شمعة يومية مكتملة"""
    if len(bars) < 2:
        return {}
    prev = bars[-2]
    h, l, c = prev["h"], prev["l"], prev["c"]
    pp = (h + l + c) / 3
    return {"PP": pp, "R1": 2*pp - l, "R2": pp + (h - l), "R3": h + 2*(pp - l),
            "S1": 2*pp - h, "S2": pp - (h - l), "S3": l - 2*(h - pp)}

def analyze_bars(bars: list[dict]):
    closes = [b["c"] for b in bars]
    price = closes[-1] if closes else
