# M60 Hunter V12 - Finnhub (ديناميكي) - ملف واحد bot.py - نسخة مصححة
import os
import re
import time
import asyncio
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
FINNHUB_KEY = os.getenv("FINNHUB_KEY", "").strip()
TZ_NAME = os.getenv("TZ", "Asia/Riyadh").strip()

SAUDI = ZoneInfo("Asia/Riyadh")

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger("M60")

def safe_log(msg: str):
    if TELEGRAM_BOT_TOKEN:
        msg = msg.replace(TELEGRAM_BOT_TOKEN, "***TOKEN***")
    if FINNHUB_KEY:
        msg = msg.replace(FINNHUB_KEY, "***KEY***")
    logger.info(msg)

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

async def fetch_with_retry(url: str, params: dict | None = None, tries: int = 3):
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

async def fetch_finnhub_price():
    if not FINNHUB_KEY:
        return None
    j = await fetch_with_retry("https://finnhub.io/api/v1/quote", {"symbol": "OANDA:SPX_USD", "token": FINNHUB_KEY})
    if j and j.get("c"):
        return float(j["c"])
    return None

async def fetch_finnhub_candles(symbol: str = "OANDA:SPX_USD", days: int = 60):
    if not FINNHUB_KEY:
        return []
    now = int(time.time())
    j = await fetch_with_retry("https://finnhub.io/api/v1/stock/candle", {"symbol": symbol, "resolution": "D", "from": now - days * 86400, "to": now, "token": FINNHUB_KEY})
    if not j or j.get("s") != "ok":
        return []
    bars = []
    for i in range(len(j["c"])):
        bars.append({"t": j["t"][i], "o": j["o"][i], "h": j["h"][i], "l": j["l"][i], "c": j["c"][i], "v": j["v"][i]})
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
            bars.append({"t": ts[i], "o": q["open"][i], "h": q["high"][i], "l": q["low"][i], "c": q["close"][i], "v": q["volume"][i] or 0})
        return bars
    except Exception:
        return []

async def get_daily_bars(limit: int = 60):
    # تصحيح: الشموع من Yahoo SPX الكاش أولاً، Finnhub بس احتياط
    bars = await fetch_yahoo_candles(days=limit)
    if bars:
        return bars[-limit:]
    bars = await fetch_finnhub_candles(days=limit)
    return bars[-limit:] if bars else []

async def get_current_price():
    global _last_error
    p = await fetch_finnhub_price()
    if p and p > 0:
        return p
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

def _sma(closes, n: int) -> float:
    vals = closes[-n:] if len(closes) >= n else closes
    return sum(vals) / len(vals) if vals else 0.0

def _ema(closes, n: int) -> float:
    if not closes:
        return 0.0
    k = 2 / (n + 1)
    e = closes[0]
    for c in closes[1:]:
        e = c * k + e * (1 - k)
    return float(e)

def _rsi(closes, n: int = 14) -> float:
    if len(closes) < n + 1:
        return 50.0
    gains = []
    losses = []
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

def _macd(closes):
    e12 = _ema(closes, 12)
    e26 = _ema(closes, 26)
    line = e12 - e26
    return line, line * 0.9, line * 0.1

def _atr(bars, n: int = 14) -> float:
    if len(bars) < 2:
        return 25.0
    trs = []
    for i in range(1, len(bars)):
        trs.append(max(bars[i]["h"] - bars[i]["l"], abs(bars[i]["h"] - bars[i-1]["c"]), abs(bars[i]["l"] - bars[i-1]["c"])))
    if not trs:
        return 25.0
    vals = trs[-n:]
    return sum(vals) / len(vals)

def _bollinger(closes):
    m = _sma(closes, 20)
    if len(closes) < 20:
        return m, m, m
    import math
    sd = math.sqrt(sum((x - m) ** 2 for x in closes[-20:]) / 20)
    return m - 2 * sd, m, m + 2 * sd

def calculate_pivot(bars):
    if len(bars) < 2:
        return {}
    prev = bars[-2]
    h, l, c = prev["h"], prev["l"], prev["c"]
    pp = (h + l + c) / 3
    return {"PP": pp, "R1": 2 * pp - l, "R2": pp + (h - l), "R3": h + 2 * (pp - l), "S1": 2 * pp - h, "S2": pp - (h - l), "S3": l - 2 * (h - pp)}

def analyze_bars(bars):
    closes = [b["c"] for b in bars]
    price = closes[-1] if closes else 0.0
    macd_line, macd_sig, macd_hist = _macd(closes)
    bb_low, bb_mid, bb_high = _bollinger(closes)
    vol_avg = sum(b["v"] for b in bars[-20:]) / 20 if bars else 1
    rel_vol = (bars[-1]["v"] / vol_avg) if bars and vol_avg else 1.0
    return {"price": price, "sma20": _sma(closes, 20), "sma50": _sma(closes, 50), "sma200": _sma(closes, 200), "ema9": _ema(closes, 9), "ema21": _ema(closes, 21), "rsi": _rsi(closes), "macd": (macd_line, macd_sig, macd_hist), "bb": (bb_low, bb_mid, bb_high), "atr": _atr(bars), "rel_volume": rel_vol}

def max_pain_from_bars(price: float, atr: float):
    return round(price / 50) * 50

def signal_for(ind: dict):
    reasons = []
    score = 50
    if ind["rsi"] < 30:
        score += 15
        reasons.append("RSI<30 تشبع بيع")
    if ind["rsi"] > 70:
        score -= 15
        reasons.append("RSI>70 تشبع شراء")
    if ind["price"] > ind["sma200"]:
        score += 10
        reasons.append("فوق SMA200")
    else:
        score -= 10
        reasons.append("تحت SMA200")
    _, _, hist = ind["macd"]
    if hist > 0:
        score += 10
        reasons.append("MACD صاعد")
    else:
        score -= 5
        reasons.append("MACD هابط")
    score = max(0, min(100, score))
    if score >= 70:
        return "BUY", score, reasons
    if score <= 35:
        return "SELL", score, reasons
    return "HOLD", score, reasons

def build_zones(pivot, atr, price):
    zones = []
    if pivot:
        for key in ["PP", "R1", "R2", "R3", "S1", "S2", "S3"]:
            if key in pivot and pivot[key] is not None:
                try:
                    lvl = float(pivot[key])
                    # تصحيح: النوع حسب موقع المنطقة من السعر، مو حسب اسمها
                    typ = "resistance" if lvl > price else "support"
                    zones.append({"name": key, "level": lvl, "type": typ, "kind": "pivot"})
                except Exception:
                    pass
    if atr and atr > 0:
        # تصحيح: حد للـ ATR عشان لا ينفجر من شموع OANDA يوم الأحد
        atr = min(atr, 90.0)
        step = atr * 0.5
        base = round(price / step) * step
        for i in range(-3, 4):
            if i == 0:
                continue
            lvl = base + i * step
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
        if name in _last_zone_hit and now_ts - _last_zone_hit[name] < ZONE_COOLDOWN:
            continue
        if z["type"] == "resistance" and lvl - tol <= price <= lvl + tol:
            if price < lvl - atr * 0.03:
                _last_zone_hit[name] = now_ts
                return ("REJECT_UP", z, f"رفض من {name} @ {lvl:.2f} | السعر {price:.2f}")
        if z["type"] == "support" and lvl - tol <= price <= lvl + tol:
            if price > lvl + atr * 0.03:
                _last_zone_hit[name] = now_ts
                return ("REJECT_DN", z, f"رفض من {name} @ {lvl:.2f} | السعر {price:.2f}")
        if z["type"] == "resistance" and price > lvl + break_tol:
            if _last_signal_price is None or abs(price - _last_signal_price) >= atr * 0.8:
                _last_zone_hit[name] = now_ts
                _last_signal_price = price
                return ("BREAK_UP", z, f"اختراق {name} @ {lvl:.2f} | السعر {price:.2f}")
        if z["type"] == "support" and price < lvl - break_tol:
            if _last_signal_price is None or abs(price - _last_signal_price) >= atr * 0.8:
                _last_zone_hit[name] = now_ts
                _last_signal_price = price
                return ("BREAK_DN", z, f"كسر {name} @ {lvl:.2f} | السعر {price:.2f}")
    return (None, None, None)

def session_name(now):
    h = now.hour + now.minute / 60
    if 1 <= h < 16.5:
        return "🌙 ليل - ES"
    if 16.5 <= h < 17.5:
        return "🌅 بري ماركت"
    if 17.5 <= h < 24:
        return "🇺🇸 رسمي"
    return "🌃 أفتر"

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

def split_msg(text: str, limit: int = 4096):
    parts, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > limit:
            parts.append(cur)
            cur = line
        else:
            cur += ("\n" if cur else "") + line
    if cur:
        parts.append(cur)
    return parts

async def send_long(update, text: str):
    for part in split_msg(text):
        await update.message.reply_text(part, parse_mode="HTML")

async def build_full_report() -> str:
    bars = await get_daily_bars(limit=60)
    if not bars:
        return f"⚠️ فشل جلب بيانات السوق. حاول لاحقاً.{DISCLAIMER}"
    ind = analyze_bars(bars)
    pivot = calculate_pivot(bars)
    price = ind["price"]
    sig, conf, reasons = signal_for(ind)
    mp = max_pain_from_bars(price, ind["atr"])
    zones = build_zones(pivot, ind["atr"], price)
    lines = [f"📊 <b>M60 Hunter V12 - Finnhub (ديناميكي)</b>", f"SPX @ {price:.2f} | {session_name(datetime.now(SAUDI))}", f"إشارة: <b>{sig}</b> ({conf}%) | RSI {ind['rsi']:.1f} | ATR {ind['atr']:.1f}", f"SMA20 {ind['sma20']:.2f} | SMA200 {ind['sma200']:.2f} | EMA9 {ind['ema9']:.2f}", f"Max Pain (تقديري): {mp:.2f} | Bias: {'Bullish 🟢' if price > mp else 'Bearish 🔴' if price < mp else 'Neutral ⚪'}", f"أسباب: {', '.join(reasons)}", "", "المناطق من الأقرب للأبعد:"]
    for z in zones[:8]:
        dist = z["level"] - price
        arrow = "⬆️" if dist > 0 else "⬇️"
        typ = "مقاومة" if z["type"] == "resistance" else "دعم"
        kind = "Pivot" if z.get("kind") == "pivot" else "ديناميكية"
        lines.append(f"{arrow} {z['name']} {z['level']:.2f} ({typ} | {kind} | {dist:+.2f})")
    lines.append(DISCLAIMER)
    return "\n".join(lines)

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("👋 مرحباً! أنا بوت SPX - M60 Hunter V12\n\n/report — تقرير SPX الآن\n/zones — المناطق من الأقرب للأبعد\n/spx — ملخص SPX فقط\n/stock <TICKER> — مثال /stock AAPL\n/subscribe — تفعيل التقرير اليومي\n/unsubscribe — إلغاء الاشتراك\n/debug — هل البوت يراقب فعلاً؟\n/test — تجربة إرسال\n/status — حالة البوت" + DISCLAIMER)

async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await cmd_start(update, context)

async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(SAUDI)
    await update.message.reply_text(f"✅ البوت يعمل.\nChat ID: {TELEGRAM_CHAT_ID}\nالجلسة: {session_name(now)}\nالمراقبة: {'🟢 شغالة' if _monitor_started else '🔴 متوقفة'}\nآخر سعر: {_last_price_seen}\nالمشتركين: {len(_subscribers)}\nالوضع: رفض + اختراق لحظي - كل الجلسات")

async def cmd_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_long(update, await build_full_report())

async def cmd_zones(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        bars = await get_daily_bars(limit=60)
        pivot = calculate_pivot(bars) if bars else {}
        ind = analyze_bars(bars) if bars else {"atr": 25.0}
        atr = ind["atr"] if ind["atr"] > 0 else 25.0
        price = await get_current_price()
        if price is None:
            await update.message.reply_text("⚠️ ما قدرت أجيب سعر حي الآن. جرب /debug")
            return
        zones = build_zones(pivot, atr, price)
        now = datetime.now(SAUDI)
        is_sunday = now.weekday() == 6
        lines = [f"📊 <b>M60 Hunter V12 - Finnhub (ديناميكي)</b>", f"📍 <b>SPX @ {price:.2f}</b> | {session_name(now)} | ATR {min(atr, 90.0):.1f}\n"]
        if is_sunday:
            lines.append("⚠️ السوق مغلق (أحد) - السعر ثابت من إغلاق الجمعة، والمناطق للمراقبة فقط.\n")
        lines.append("المناطق من الأقرب للأبعد:")
        for z in zones[:8]:
            dist = z["level"] - price
            arrow = "⬆️" if dist > 0 else "⬇️"
            typ = "مقاومة" if z["type"] == "resistance" else "دعم"
            kind = "Pivot" if z.get("kind") == "pivot" else "ديناميكية"
            lines.append(f"{arrow} {z['name']} {z['level']:.2f} ({typ} | {kind} | {dist:+.2f})")
        lines.append(DISCLAIMER)
        await send_long(update, "\n".join(lines))
    except Exception as exc:
        safe_log(f"zones error: {exc}")
        await update.message.reply_text("⚠️ فشل جلب المناطق.")

async def cmd_spx(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await cmd_report(update, context)

async def cmd_stock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("استخدم: /stock AAPL")
        return
    ticker = context.args[0].strip().upper()
    if not re.match(r"^[A-Z^]{1,10}$", ticker):
        await update.message.reply_text("تيكر غير صالح")
        return
    sym = ticker if ticker != "SPX" else "%5EGSPC"
    bars = await fetch_yahoo_candles(sym, days=60)
    if not bars:
        await update.message.reply_text(f"⚠️ لا توجد بيانات لـ {ticker}")
        return
    ind = analyze_bars(bars)
    sig, conf, reasons = signal_for(ind)
    await update.message.reply_text(f"<b>{ticker}</b> {ind['price']:.2f} | {sig} {conf}%\nRSI {ind['rsi']:.1f} | SMA20 {ind['sma20']:.2f} | SMA200 {ind['sma200']:.2f}\n{', '.join(reasons)}{DISCLAIMER}", parse_mode="HTML")

async def cmd_subscribe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _subscribers.add(update.effective_chat.id)
    await update.message.reply_text("✅ تم الاشتراك في التقرير اليومي")

async def cmd_unsubscribe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _subscribers.discard(update.effective_chat.id)
    await update.message.reply_text("❌ تم إلغاء الاشتراك")

async def cmd_debug(update: Update, context: ContextTypes.DEFAULT_TYPE):
    price = await get_current_price()
    txt = (f"🔍 <b>DEBUG - هل البوت حي؟</b>\n\nالمراقبة: {'🟢 شغالة' if _monitor_started else '🔴 متوقفة'}\nآخر سعر شافه البوت: {_last_price_seen}\nالسعر الحي الآن: {price}\nآخر فحص: {_last_check_time}\nآخر خطأ: {_last_error or 'لا يوجد - كل شي تمام'}\nالجلسة: {session_name(datetime.now(SAUDI))}\n\nإذا السعر الحي يتغير وآخر فحص قبل ثواني، البوت شغال 100%.")
    await update.message.reply_text(txt, parse_mode="HTML")

async def cmd_test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    price = await get_current_price()
    await update.message.reply_text(f"🧪 <b>تجربة إرسال</b>\nالسعر الحي: {price}\nالمراقبة: {'🟢 شغالة' if _monitor_started else '🔴 متوقفة'}", parse_mode="HTML")
    await update.message.reply_text(f"🟢 <b>رفض من دعم (تجريبي)</b>\nرفض من DYN+1 @ {price:.2f} | السعر {price:.2f}\n📊 SPX | {session_name(datetime.now(SAUDI))}\n👉 فكر <b>CALL</b>", parse_mode="HTML")

async def monitor_loop(app: Application):
    global _monitor_started, _last_price_seen, _last_check_time, _last_heartbeat, _last_error
    _monitor_started = True
    safe_log(f"Monitor loop started - interval {CHECK_INTERVAL}s")
    while True:
        try:
            _last_check_time = datetime.now(SAUDI).strftime("%H:%M:%S")
            price = await get_current_price()
            if price is None:
                await asyncio.sleep(CHECK_INTERVAL)
                continue
            _last_price_seen = round(price, 2)
            bars = await get_daily_bars(limit=60)
            pivot = calculate_pivot(bars) if bars else {}
            atr = analyze_bars(bars)["atr"] if bars else 25.0
            if not atr or atr <= 0:
                atr = 25.0
            zones = build_zones(pivot, atr, price)
            signal, zone, detail = check_rejection_breakout(price, zones, atr)
            if signal:
                msg = format_signal_msg(signal, detail, price)
                await app.bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=msg, parse_mode="HTML")
                safe_log(f"Signal sent: {signal} {detail}")
            now_ts = time.time()
            if now_ts - _last_heartbeat > HEARTBEAT_HOURS * 3600:
                _last_heartbeat = now_ts
                await app.bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=f"💓 البوت حي ويراقب\nآخر سعر: {price:.2f} | {session_name(datetime.now(SAUDI))}\nآخر فحص: {_last_check_time}")
        except Exception as exc:
            _last_error = str(exc)
            safe_log(f"Monitor loop error: {exc}")
        await asyncio.sleep(CHECK_INTERVAL)

async def _post_init(app: Application):
    global _monitor_task
    if _monitor_task is None:
        _monitor_task = asyncio.create_task(monitor_loop(app))

async def error_handler(update, context):
    safe_log(f"bot_error: {context.error}")
    try:
        if update and update.effective_message:
            await update.effective_message.reply_text("⚠️ صار خطأ، حاول مرة ثانية.")
    except Exception:
        pass

async def send_scheduled_report(app: Application) -> None:
    try:
        text = await build_full_report()
        await app.bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=text[:4096], parse_mode="HTML")
        safe_log("Scheduled report sent")
    except Exception as exc:
        safe_log(f"scheduled report error: {exc}")

async def on_tradingview_alert(payload: dict, app: Application):
    try:
        raw = payload.get("message", "") if isinstance(payload, dict) else str(payload)
        parts = raw.split("|")
        if len(parts) < 3:
            return None
        sig = parts[0].strip()
        price = float(parts[2])
        detail = f"{sig} | @ {price:.2f}"
        msg = format_signal_msg(sig, detail, price)
        await app.bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=msg, parse_mode="HTML")
        return {"signal": sig, "price": price}
    except Exception as exc:
        safe_log(f"tradingview alert error: {exc}")
        return None

def build_application() -> Application:
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).post_init(_post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("report", cmd_report))
    app.add_handler(CommandHandler("zones", cmd_zones))
    app.add_handler(CommandHandler("spx", cmd_spx))
    app.add_handler(CommandHandler("stock", cmd_stock))
    app.add_handler(CommandHandler("subscribe", cmd_subscribe))
    app.add_handler(CommandHandler("unsubscribe", cmd_unsubscribe))
    app.add_handler(CommandHandler("debug", cmd_debug))
    app.add_handler(CommandHandler("test", cmd_test))
    app.add_error_handler(error_handler)
    return app

def main():
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("ERROR: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID missing", flush=True)
        return
    app = build_application()
    print("Bot started - polling... M60 Hunter V12 merged", flush=True)
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)

if __name__ == "__main__":
    main()
