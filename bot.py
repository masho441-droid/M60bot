# bot.py - M60 Hunter V12
import os
import asyncio
import logging
from datetime import datetime, timezone
import httpx
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
FINNHUB_KEY = os.environ.get("FINNHUB_KEY", "")

SYMBOL = "BINANCE:BTCUSDT"
CHECK_INTERVAL = 60

_last_price = None
_last_check = None
_monitor_started = False
_monitor_task = None

async def fetch_price():
    # جرب Finnhub أول، بعدين Yahoo
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                "https://finnhub.io/api/v1/quote",
                params={"symbol": SYMBOL, "token": FINNHUB_KEY}
            )
            data = r.json()
            if data and data.get("c"):
                return float(data["c"])
    except Exception as e:
        logger.info(f"Finnhub fail: {e}")

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                "https://query1.finance.yahoo.com/v8/finance/chart/BTC-USD",
                params={"range": "1d", "interval": "1m"},
                headers={"User-Agent": "Mozilla/5.0"}
            )
            data = r.json()
            result = data.get("chart", {}).get("result", [])
            if not result:
                return None
            meta = result[0].get("meta", {})
            price = meta.get("regularMarketPrice")
            if price:
                return float(price)
    except Exception as e:
        logger.info(f"Yahoo fail: {e}")
    return None

async def monitor_loop(app):
    global _last_price, _last_check, _monitor_started
    _monitor_started = True
    print("Monitor loop started")
    logger.info("Monitor loop started")
    while True:
        try:
            price = await fetch_price()
            _last_check = datetime.now(timezone.utc)
            if price is None:
                # السوق مغلق أو البيانات فاضية - لا تموت، انتظر وكمل
                print("Market closed or empty data, waiting...")
                await asyncio.sleep(CHECK_INTERVAL)
                continue
            _last_price = price
            print(f"Check OK: {price} at {_last_check}")
            # هنا تحط منطق M60 حقك - إذا فيه إشارة أرسلها
            # if signal: await app.bot.send_message(chat_id=CHAT_ID, text="...")
        except Exception as e:
            # أي خطأ لا يقتل المراقبة أبداً
            print(f"Monitor error (ignored): {e}")
            _last_check = datetime.now(timezone.utc)
            await asyncio.sleep(CHECK_INTERVAL)
            continue
        await asyncio.sleep(CHECK_INTERVAL)

async def post_init(app):
    global _monitor_task
    if _monitor_task is None:
        _monitor_task = asyncio.create_task(monitor_loop(app))

def build_application():
    application = Application.builder().token(TOKEN).post_init(post_init).build()
    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("debug", cmd_debug))
    application.add_handler(CommandHandler("status", cmd_debug))
    return application

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("M60 Hunter V12 شغال ✅\nأرسل /debug للفحص")

async def cmd_debug(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global _last_price, _last_check, _monitor_started
    if _last_check is None:
        last_str = "None - لم يتم فحص بعد"
    else:
        diff = (datetime.now(timezone.utc) - _last_check).total_seconds()
        if diff < 60:
            last_str = "قبل ثواني"
        elif diff < 3600:
            last_str = f"قبل {int(diff//60)} دقيقة"
        else:
            last_str = f"قبل {int(diff//3600)} ساعة"
    status = "🟢 شغالة" if _monitor_started else "🔴 متوقفة"
    price_str = f"{_last_price}" if _last_price else "لا يوجد - السوق مغلق"
    text = (
        f"🔍 DEBUG\n"
        f"المراقبة: {status}\n"
        f"آخر سعر: {price_str}\n"
        f"آخر فحص: {last_str}\n"
        f"السوق: الأحد مغلق - ينتظر الافتتاح"
    )
    await update.message.reply_text(text)

if __name__ == "__main__":
    app = build_application()
    app.run_polling()
