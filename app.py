# app.py - ويب وهمي + بوت شغال مع بعض
# هذا يحل مشكلة Port scan timeout في Render Web Service
import os
import threading
import asyncio
from flask import Flask

# استورد البوت من bot.py
from bot import build_application

app = Flask(__name__)

@app.route("/")
def home():
    return "M60 Hunter V12 - Bot is running ✅", 200

@app.route("/health")
def health():
    return "OK", 200

def run_bot():
    # شغل البوت في ثريد لحاله عشان ما يوقف الويب
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    application = build_application()
    # هذا يشغل post_init اللي يشغل المراقبة
    loop.run_until_complete(application.initialize())
    loop.run_until_complete(application.start())
    loop.run_until_complete(application.updater.start_polling())
    loop.run_forever()

if __name__ == "__main__":
    # 1. شغل البوت أول
    t = threading.Thread(target=run_bot, daemon=True)
    t.start()
    # 2. شغل الويب الوهمي على بورت Render
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
