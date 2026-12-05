import logging
import time
import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
from config import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID

# --- استيراد بيانات السوق - مع بديل آمن ---
try:
    from market_data import get_daily_bars, get_previous_close, MarketDataError
except ImportError:
    get_daily_bars = None
    get_previous_close = None
    class MarketDataError(Exception):
        pass

try:
    from market_data import get_live_price as _md_live_price
except ImportError:
    _md_live_price = None

from indicators import calculate_pivot, calculate_trend, calculate_atr
from report import build_report

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
SAUDI = ZoneInfo("Asia/Riyadh")

# ============ إعدادات موثوقة ============
CHECK_INTERVAL = 5          # فحص كل 5 ثواني - لحظي
ZONE_COOLDOWN = 300         # لا تكرر نفس المنطقة إلا بعد 5 دقايق
HEARTBEAT_HOURS = 6         # رسالة "أنا حي" كل 6 ساعات عشان تتطمن
_last_heartbeat = 0
_last_zone_hit = {}
_last_signal_price = None
_monitor_task = None
_monitor_started = False
_last_price_seen = None
_last_check_time = None
_last_error = None

# ============ السعر الحي - لا يعتمد على market_data فقط ============
async def fetch_yahoo_price(symbol: str):
    """يجيب سعر حي من Yahoo بدون أي مكتبة إضافية"""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1m&range=1d"
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        async with httpx.AsyncClient(timeout=6) as c:
            r = await c.get(url, headers=headers)
            j = r.json()
            meta = j["chart"]["result"][0]["meta"]
            p = meta.get("regularMarketPrice") or meta.get("previousClose")
            return float(p) if p else None
    except Exception as e:
        logger.warning("Yahoo %s failed: %s", symbol, e)
        return None

async def get_current_price():
    """1) market_data 2) Yahoo ES 3) Yahoo SPX - لازم واحد ينجح"""
    global _last_error
    # 1) من market_data إذا موجود
    if _md_live_price is not None:
        try:
            p = _md_live_price()
            if asyncio.iscoroutine(p):
                p = await p
            if p and float(p) > 0:
                return float(p)
        except Exception as e:
            _last_error = f"market_data get_live_price: {e}"
    # 2) Yahoo ES - هو الأصح في الليل
    now = datetime.now(SAUDI)
    h = now.hour + now.minute / 60
    # ليلاً ES، نهاراً SPX
    first = "ES=F" if h < 16.5 or h >= 24 else "%5EGSPC"
    second = "%5EGSPC" if first == "ES=F" else "ES=F"
    p = await fetch_yahoo_price(first)
    if p:
        return p
    p = await fetch_yahoo_price(second)
    if p:
        return p
    _last_error = "كل مصادر السعر فشلت"
    return None

def session_name(now):
    h = now.hour + now.minute / 60
    if 1 <= h < 16.5:
        return "🌙 ليل - ES"
    if 16.5 <= h < 17.5:
        return "🌅 بري ماركت"
    if 17.5 <= h < 24:
        return "🇺🇸 رسمي"
    return "🌃 أفتر"

# ============ المناطق - يومية + ديناميكية ============
def build_zones(pivot, atr, price):
    zones = []
    if pivot:
        mapping = [
            ("PP", "support" if price >= pivot.get("PP", price) else "resistance"),
            ("R1", "resistance"), ("R2", "resistance"), ("R3", "resistance"),
            ("S1", "support"), ("S2", "support"), ("S3", "support"),
        ]
        for key, typ in mapping:
            if key in pivot and pivot[key] is not None:
                try:
                    zones.append({"name": key, "level": float(pivot[key]), "type": typ, "kind": "pivot"})
                except:
                    pass
    # --- مناطق ديناميكية: كل 0.5 ATR حول السعر ---
    # هذا هو الإصلاح الأساسي: السعر دايماً قريب من منطقة، حتى لو Pivot بعيد
    if atr and atr > 0:
        step = atr * 0.5
        # 3 فوق + 3 تحت
        base = round(price / step) * step
        for i in range(-3, 4):
            if i == 0:
                continue
            lvl = base + i * step
            # لا تضف منطقة قريبة جداً من Pivot موجودة أصلاً (أقل من 0.2 ATR)
            if any(abs(lvl - z["level"]) < atr * 0.2 for z in zones):
                continue
            typ = "resistance" if lvl > price else "support"
            zones.append({"name": f"DYN{i:+d}", "level": float(lvl), "type": typ, "kind": "dyn"})
    zones.sort(key=lambda z: abs(z["level"] - price))
    return zones

def check_rejection_breakout(price, zones, atr):
    global _last_signal_price
    now_ts = time.time()
    tol = atr * 0.30
    break_tol = atr * 0.15

    for z in zones:
        lvl = z["level"]
        name = z["name"]
        # كول داون 5 دقايق لكل منطقة
        if name in _last_zone_hit and now_ts - _last_zone_hit[name] < ZONE_COOLDOWN:
            continue

        # رفض من مقاومة: دخل منطقة المقاومة ورجع تحتها
        if z["type"] == "resistance" and lvl - tol <= price <= lvl + tol:
            if price < lvl - atr * 0.03:
                _last_zone_hit[name] = now_ts
                return ("REJECT_UP", z, f"رفض من {name} @ {lvl:.2f} | السعر {price:.2f}")

        # رفض من دعم
        if z["type"] == "support" and lvl - tol <= price <= lvl + tol:
            if price > lvl + atr * 0.03:
                _last_zone_hit[name] = now_ts
                return ("REJECT_DN", z, f"رفض من {name} @ {lvl:.2f} | السعر {price:.2f}")

        # اختراق فوق
        if z["type"] == "resistance" and price > lvl + break_tol:
            if _last_signal_price is None or abs(price - _last_signal_price) >= atr * 0.8:
                _last_zone_hit[name] = now_ts
                _last_signal_price = price
                return ("BREAK_UP", z, f"اختراق {name} @ {lvl:.2f} | السعر {price:.2f}")

        # كسر تحت
        if z["type"] == "support" and price < lvl - break_tol:
            if _last_signal_price is None or abs(price - _last_signal_price) >= atr * 0.8:
                _last_zone_hit[name] = now_ts
                _last_signal_price = price
                return ("BREAK_DN", z, f"كسر {name} @ {lvl:.2f} | السعر {price:.2f}")
    return (None, None, None)

def format_signal_msg(signal, detail, price):
    now = datetime.now(SAUDI)
    sess = session_name(now)
    if signal == "REJECT_UP":
        return f"🔴 <b>رفض من مقاومة</b>\n{detail}\n📊 SPX | {sess}\n👉 فكر <b>PUT</b> - وقف فوق المنطقة بـ 0.5 ATR"
    if signal == "REJECT_DN":
        return f"🟢 <b>رفض من دعم</b>\n{detail}\n📊 SPX | {sess}\n👉 فكر <b>CALL</b> - وقف تحت المنطقة بـ 0.5 ATR"
    if signal == "BREAK_UP":
        return f"🚀 <b>اختراق فوق</b>\n{detail}\n📊 SPX | {sess}\n👉 <b>CALL</b> مع إعادة اختبار - لا تلحق السعر"
    if signal == "BREAK_DN":
        return f"📉 <b>كسر تحت</b>\n{detail}\n📊 SPX | {sess}\n👉 <b>PUT</b> مع إعادة اختبار - لا تلحق السعر"
    return detail

# ============ الأوامر القديمة ============
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "👋 مرحباً! أنا بوت SPX.\n\n"
        "/report — تقرير SPX الآن\n"
        "/zones — المناطق
