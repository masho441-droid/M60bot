import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
from config import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
from market_data import get_daily_bars, get_previous_close, MarketDataError
# حاول نجيب سعر لحظي، إذا ما كان موجود في market_data نستخدم آخر بار
try:
    from market_data import get_live_price
except ImportError:
    get_live_price = None

from indicators import calculate_pivot, calculate_trend, calculate_atr
from report import build_report

logger = logging.getLogger(__name__)
SAUDI = ZoneInfo("Asia/Riyadh")

# ============ حالة الرفض / الاختراق ============
last_zone_hit = {}  # اسم المنطقة -> آخر وقت أرسلنا فيه
last_signal_price = None

def session_name(now):
    h = now.hour + now.minute / 60
    if 1 <= h < 16.5:
        return "🌙 ليل - ES"
    if 16.5 <= h < 17.5:
        return "🌅 بري ماركت"
    if 17.5 <= h < 24:
        return "🇺🇸 رسمي"
    return "🌃 أفتر"

def build_zones(pivot, atr, price):
    """يبني قائمة المناطق من pivot اللي عندك + ATR - مرتبة من الأقرب للأبعد"""
    zones = []
    # pivot عندك يرجع dict فيه R1,R2,R3,S1,S2,S3,PP - نتأكد من أسمائها
    mapping = [
        ("PP", "support" if price >= pivot.get("PP", price) else "resistance"),
        ("R1", "resistance"), ("R2", "resistance"), ("R3", "resistance"),
        ("S1", "support"), ("S2", "support"), ("S3", "support"),
    ]
    for key, typ in mapping:
        if key in pivot and pivot[key] is not None:
            zones.append({"name": key, "level": float(pivot[key]), "type": typ})
    # رتب من الأقرب للأبعد بالنسبة للسعر الحالي
    zones.sort(key=lambda z: abs(z["level"] - price))
    return zones

def check_rejection_breakout(price, zones, atr):
    """لحظي - يرجع (signal, zone, detail) أو (None, None, None)"""
    global last_signal_price
    now_ts = time.time()
    tol = atr * 0.3
    break_tol = atr * 0.2

    for z in zones:
        lvl = z["level"]
        name = z["name"]
        # لا تكرر نفس المنطقة خلال 60 ثانية
        if name in last_zone_hit and now_ts - last_zone_hit[name] < 60:
            continue

        # رفض من مقاومة
        if z["type"] == "resistance" and lvl - tol <= price <= lvl + tol:
            if price < lvl - atr * 0.05:
                last_zone_hit[name] = now_ts
                return ("REJECT_UP", z, f"رفض من {name} @ {lvl:.2f} | السعر {price:.2f}")

        # رفض من دعم
        if z["type"] == "support" and lvl - tol <= price <= lvl + tol:
            if price > lvl + atr * 0.05:
                last_zone_hit[name] = now_ts
                return ("REJECT_DN", z, f"رفض من {name} @ {lvl:.2f} | السعر {price:.2f}")

        # اختراق فوق مقاومة
        if z["type"] == "resistance" and price > lvl + break_tol:
            if last_signal_price is None or abs(price - last_signal_price) >= atr * 1.0:
                last_zone_hit[name] = now_ts
                last_signal_price = price
                return ("BREAK_UP", z, f"اختراق {name} @ {lvl:.2f} | السعر {price:.2f}")

        # كسر تحت دعم
        if z["type"] == "support" and price < lvl - break_tol:
            if last_signal_price is None or abs(price - last_signal_price) >= atr * 1.0:
                last_zone_hit[name] = now_ts
                last_signal_price = price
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

async def get_current_price(bars):
    if get_live_price is not None:
        try:
            p = get_live_price()
            if p:
                return float(p)
        except Exception as e:
            logger.warning("get_live_price failed: %s", e)
    # بديل: آخر إغلاق من البارات
    if bars:
        return float(bars[-1].get("close", bars[-1].get("c", 0)))
    return None

# ============ الأوامر القديمة - مثل ما هي ============
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "👋 مرحباً! أنا بوت SPX.\n\n"
        "/report — تقرير SPX الآن\n"
        "/zones — المناطق من الأقرب للأبعد\n"
        "/status — حالة البوت\n"
        "/help — المساعدة"
    )

async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "📖 الأوامر المتاحة:\n"
        "/report — إرسال تقرير SPX فوراً\n"
        "/zones — مناطق الرفض والاختراق مرتبة من الأقرب\n"
        "/status — حالة البوت\n"
        "/help — هذه القائمة"
    )

async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    now = datetime.now(SAUDI)
    await update.message.reply_text(
        f"✅ البوت يعمل.\nChat ID: {TELEGRAM_CHAT_ID}\n"
        f"الجلسة: {session_name(now)}\n"
        f"الوضع: رفض + اختراق لحظي - كل الجلسات"
    )

async def cmd_report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        bars = get_daily_bars(limit=60)
        pivot = calculate_pivot(bars)
        trend = calculate_trend(bars)
        atr = calculate_atr(bars)
        prev_close = get_previous_close()
        text = build_report(pivot, trend, atr, prev_close)
        await update.message.reply_text(text)
    except MarketDataError as exc:
        logger.error("Market data error: %s", exc)
        await update.message.reply_text("⚠️ فشل جلب بيانات السوق. حاول لاحقاً.")
    except Exception as exc:
        logger.exception("Unexpected error: %s", exc)
        await update.message.reply_text("⚠️ خطأ غير متوقع.")

# ============ أمر جديد: المناطق ============
async def cmd_zones(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        bars = get_daily_bars(limit=60)
        pivot = calculate_pivot(bars)
        atr = calculate_atr(bars)
        price = await get_current_price(bars)
        zones = build_zones(pivot, atr, price)
        now = datetime.now(SAUDI)
        lines = [f"📍 <b>SPX @ {price:.2f}</b> | {session_name(now)}\n", "المناطق من الأقرب للأبعد:"]
        for z in zones:
            dist = z["level"] - price
            arrow = "⬆️" if dist > 0 else "⬇️"
            typ = "مقاومة" if z["type"] == "resistance" else "دعم"
            lines.append(f"{arrow} {z['name']} {z['level']:.2f} ({typ} | {dist:+.2f})")
        await update.message.reply_text("\n".join(lines), parse_mode="HTML")
    except Exception as exc:
        logger.exception("zones error: %s", exc)
        await update.message.reply_text("⚠️ فشل جلب المناطق.")

# ============ الفحص اللحظي - يشتغل كل 10 ثواني ============
async def check_live_job(context: ContextTypes.DEFAULT_TYPE):
    try:
        bars = get_daily_bars(limit=60)
        pivot = calculate_pivot(bars)
        atr = calculate_atr(bars)
        price = await get_current_price(bars)
        if price is None or not atr:
            return
        zones = build_zones(pivot, atr, price)
        signal, zone, detail = check_rejection_breakout(price, zones, atr)
        if signal:
            msg = format_signal_msg(signal, detail, price)
            await context.bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=msg, parse_mode="HTML")
            logger.info("Signal sent: %s %s", signal, detail)
    except Exception as exc:
        logger.error("Live check failed: %s", exc)

# ============ Webhook من TradingView - لحظي 100% ============
async def on_tradingview_alert(payload: dict, app: Application):
    """app.py يناديها لما يجي Webhook من TradingView"""
    raw = payload.get("message", "") if isinstance(payload, dict) else str(payload)
    parts = raw.split("|")
    if len(parts) < 3:
        return None
    sig = parts[0].strip()
    try:
        price = float(parts[2])
    except:
        return None
    detail = f"{sig} | @ {price:.2f}"
    msg = format_signal_msg(sig, detail, price)
    await app.bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=msg, parse_mode="HTML")
    return {"signal": sig, "price": price}

async def send_scheduled_report(app: Application) -> None:
    try:
        bars = get_daily_bars(limit=60)
        pivot = calculate_pivot(bars)
        trend = calculate_trend(bars)
        atr = calculate_atr(bars)
        prev_close = get_previous_close()
        text = build_report(pivot, trend, atr, prev_close)
        await app.bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=text)
        logger.info("Scheduled report sent to chat %s", TELEGRAM_CHAT_ID)
    except Exception as exc:
        logger.error("Failed to send scheduled report: %s", exc)

def build_application() -> Application:
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("report", cmd_report))
    app.add_handler(CommandHandler("zones", cmd_zones))
    # الفحص اللحظي كل 10 ثواني - كل الجلسات
    if app.job_queue is not None:
        app.job_queue.run_repeating(check_live_job, interval=10, first=5)
    return app
