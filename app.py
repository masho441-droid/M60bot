# app.py - ويب وهمي + بوت
import os
import threading
import asyncio
from flask import Flask
from bot import build_application

app = Flask(__name__)

@app.route("/")
def home():
    return "M60 Hunter V12 - Bot is running", 200

@app.route("/health")
def health():
    return "OK", 200

def run_bot():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    application = build_application()
    loop.run_until_complete(application.initialize())
    loop.run_until_complete(application.start())
    loop.run_until_complete(application.updater.start_polling())
    print("Bot started - polling...")
    loop.run_forever()

if __name__ == "__main__":
    t = threading.Thread(target=run_bot, daemon=True)
    t.start()
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
