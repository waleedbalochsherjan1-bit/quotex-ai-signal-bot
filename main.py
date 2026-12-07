"""
QUOTEX LIVE FOREX SIGNAL ANALYZER
Manual, read-only analysis using Twelve Data Forex candles.
No Quotex login, no automatic alerts, and no trade execution.
"""

import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone

import requests
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
TWELVE_DATA_API_KEY = os.getenv("TWELVE_DATA_API_KEY", "").strip()
DB_PATH = os.getenv("DB_PATH", "signals.db")

API_URL = "https://api.twelvedata.com/time_series"
PAIRS = [
    ("EUR/USD", "EUR/USD"),
    ("GBP/USD", "GBP/USD"),
    ("USD/JPY", "USD/JPY"),
    ("AUD/USD", "AUD/USD"),
    ("USD/CHF", "USD/CHF"),
    ("USD/CAD", "USD/CAD"),
    ("NZD/USD", "NZD/USD"),
]
TIMEFRAMES = {
    "M1": ("1min", 1, "2 minutes"),
    "M5": ("5min", 5, "10 minutes"),
}

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("forex-signal-bot")

# Per-user temporary selection: {user_id: {"pair": "...", "tf": "M1"}}
user_choices = {}


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS outcomes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                pair TEXT,
                timeframe TEXT,
                signal TEXT,
                confidence INTEGER,
                outcome TEXT,
                created_at TEXT
            )
            """
        )
        conn.commit()


def forex_weekday_check():
    """Basic weekday guard. Feed freshness is checked separately."""
    now_utc = datetime.now(timezone.utc)
    if now_utc.weekday() >= 5:
        return False, "Forex weekend session: market is normally closed."
    return True, ""


def get_candles(symbol: str, interval: str, minutes: int):
    if not TWELVE_DATA_API_KEY:
        raise RuntimeError("Railway variable TWELVE_DATA_API_KEY is missing.")

    params = {
        "symbol": symbol,
        "interval": interval,
        "outputsize": 100,
        "timezone": "UTC",
        "apikey": TWELVE_DATA_API_KEY,
    }
    response = requests.get(API_URL, params=params, timeout=20)
    response.raise_for_status()
    payload = response.json()

    if payload.get("status") == "error" or "values" not in payload:
        message = payload.get("message", "Unknown Twelve Data response")
        raise RuntimeError(f"Twelve Data: {message}")

    rows = []
    for item in reversed(payload["values"]):
        stamp = datetime.strptime(item["datetime"], "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc
        )
        rows.append(
            {
                "time": stamp,
                "open": float(item["open"]),
                "high": float(item["high"]),
                "low": float(item["low"]),
                "close": float(item["close"]),
            }
        )

    # Exclude the currently forming candle. Analyze only completed candles.
    now = datetime.now(timezone.utc)
    closed = [
        candle for candle in rows
        if candle["time"] + timedelta(minutes=minutes) <= now
    ]

    if len(closed) < 35:
        raise RuntimeError(
            f"Not enough completed candles received ({len(closed)}). "
            "Try again after the feed updates."
        )

    latest_age = (now - (closed[-1]["time"] + timedelta(minutes=minutes))).total_seconds()
    if latest_age > max(240, minutes * 60 * 3):
        raise RuntimeError(
            "Market feed looks stale. No signal generated; check again later."
        )

    return closed


def ema(values, period):
    multiplier = 2 / (period + 1)
    result = values[0]
    for value in values[1:]:
        result = (value * multiplier) + (result * (1 - multiplier))
    return result


def rsi(values, period=14):
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    recent = changes[-period:]
    gains = [max(change, 0) for change in recent]
    losses = [abs(min(change, 0)) for change in recent]
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def analyze(candles, timeframe):
    closes = [c["close"] for c in candles]
    latest = candles[-1]
    previous = candles[-2]

    ema9 = ema(closes[-40:], 9)
    ema21 = ema(closes[-60:], 21)
    current_rsi = rsi(closes, 14)

    bullish_points = 0
    bearish_points = 0
    reasons = []

    if ema9 > ema21:
        bullish_points += 1
        reasons.append("EMA 9 is above EMA 21 (bullish trend)")
    elif ema9 < ema21:
        bearish_points += 1
        reasons.append("EMA 9 is below EMA 21 (bearish trend)")
    else:
        reasons.append("EMA trend is flat")

    if latest["close"] > ema9:
        bullish_points += 1
        reasons.append("Price closed above EMA 9")
    elif latest["close"] < ema9:
        bearish_points += 1
        reasons.append("Price closed below EMA 9")

    if latest["close"] > previous["close"]:
        bullish_points += 1
        reasons.append("Latest closed candle moved upward")
    elif latest["close"] < previous["close"]:
        bearish_points += 1
        reasons.append("Latest closed candle moved downward")

    if 50 < current_rsi < 68:
        bullish_points += 1
        reasons.append(f"RSI {current_rsi:.1f}: positive momentum, not strongly overbought")
    elif 32 < current_rsi < 50:
        bearish_points += 1
        reasons.append(f"RSI {current_rsi:.1f}: negative momentum, not strongly oversold")
    elif current_rsi >= 68:
        reasons.append(f"RSI {current_rsi:.1f}: bullish but near overbought zone")
    else:
        reasons.append(f"RSI {current_rsi:.1f}: weak/oversold zone")

    difference = abs(bullish_points - bearish_points)
    if bullish_points >= 3 and bullish_points > bearish_points:
        signal = "CALL"
        confidence = min(90, 55 + bullish_points * 8 - bearish_points * 5)
    elif bearish_points >= 3 and bearish_points > bullish_points:
        signal = "PUT"
        confidence = min(90, 55 + bearish_points * 8 - bullish_points * 5)
    else:
        signal = "NO TRADE"
        confidence = 50 + difference * 3

    # Avoid presenting the score as a statistical win probability.
    return signal, int(max(40, min(90, confidence))), current_rsi, reasons


def pair_keyboard():
    rows = []
    for i in range(0, len(PAIRS), 2):
        row = [
            InlineKeyboardButton(PAIRS[i][0], callback_data=f"pair:{PAIRS[i][1]}")
        ]
        if i + 1 < len(PAIRS):
            row.append(
                InlineKeyboardButton(
                    PAIRS[i + 1][0], callback_data=f"pair:{PAIRS[i + 1][1]}"
                )
            )
        rows.append(row)
    return InlineKeyboardMarkup(rows)


def timeframe_keyboard():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("M1", callback_data="tf:M1"),
                InlineKeyboardButton("M5", callback_data="tf:M5"),
            ],
            [InlineKeyboardButton("Change pair", callback_data="back:pairs")],
        ]
    )


def analyze_keyboard():
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Analyze now", callback_data="analyze")],
            [InlineKeyboardButton("Change timeframe", callback_data="back:tf")],
            [InlineKeyboardButton("Change pair", callback_data="back:pairs")],
        ]
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_choices[update.effective_user.id] = {}
    await update.message.reply_text(
        "🤖 QUOTEX LIVE FOREX SIGNAL ANALYZER\n\n"
        "Live Forex data only — OTC removed.\n"
        "Manual analysis only. No automatic alerts or trade execution.\n\n"
        "Choose a Forex pair:",
        reply_markup=pair_keyboard(),
    )


async def handle_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    choice = user_choices.setdefault(user_id, {})

    if query.data == "back:pairs":
        choice.clear()
        await query.edit_message_text("Choose a Forex pair:", reply_markup=pair_keyboard())
        return

    if query.data == "back:tf":
        await query.edit_message_text(
            f"Pair: {choice.get('pair', 'Not selected')}\nChoose timeframe:",
            reply_markup=timeframe_keyboard(),
        )
        return

    if query.data.startswith("pair:"):
        choice["pair"] = query.data.split(":", 1)[1]
        await query.edit_message_text(
            f"Selected pair: {choice['pair']}\nChoose timeframe:",
            reply_markup=timeframe_keyboard(),
        )
        return

    if query.data.startswith("tf:"):
        choice["tf"] = query.data.split(":", 1)[1]
        if not choice.get("pair"):
            await query.edit_message_text("Choose a pair first:", reply_markup=pair_keyboard())
            return
        await query.edit_message_text(
            f"Pair: {choice['pair']}\nTimeframe: {choice['tf']}\n\n"
            "Press Analyze now when you want a fresh manual analysis.",
            reply_markup=analyze_keyboard(),
        )
        return

    if query.data.startswith("outcome:"):
        parts = query.data.split(":")
        outcome = parts[1]
        signal_id = int(parts[2])
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("UPDATE outcomes SET outcome=? WHERE id=?", (outcome, signal_id))
            conn.commit()
        await query.edit_message_text(f"Outcome saved: {outcome} ✅")
        return

    if query.data == "analyze":
        pair = choice.get("pair")
        tf = choice.get("tf")
        if not pair or tf not in TIMEFRAMES:
            await query.edit_message_text("Please choose pair and timeframe first.", reply_markup=pair_keyboard())
            return

        is_weekday, reason = forex_weekday_check()
        if not is_weekday:
            await query.edit_message_text(f"⛔ NO TRADE\n{reason}")
            return

        await query.edit_message_text(
            f"Checking {pair} {tf} candles...\nPlease wait."
        )

        interval, minutes, expiry = TIMEFRAMES[tf]
        try:
            candles = await asyncio.to_thread(
                get_candles, pair, interval, minutes
            )
            signal, confidence, current_rsi, reasons = analyze(candles, tf)
            last_candle_time = candles[-1]["time"].strftime("%Y-%m-%d %H:%M UTC")

            with sqlite3.connect(DB_PATH) as conn:
                cursor = conn.execute(
                    """
                    INSERT INTO outcomes
                    (user_id, pair, timeframe, signal, confidence, outcome, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        user_id, pair, tf, signal, confidence, "PENDING",
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
                signal_id = cursor.lastrowid
                conn.commit()

            reason_text = "\n".join(f"• {item}" for item in reasons)
            message = (
                f"📊 {pair} — {tf} ANALYSIS\n\n"
                f"Signal: {signal}\n"
                f"Analysis score: {confidence}/100\n"
                f"RSI(14): {current_rsi:.1f}\n"
                f"Suggested observation window: {expiry}\n"
                f"Last completed candle: {last_candle_time}\n\n"
                f"Reasons:\n{reason_text}\n\n"
                "⚠️ Score is a rule-based analysis score, NOT a measured win probability. "
                "Confirm the price on your Quotex chart and use demo testing only."
            )
            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("WIN", callback_data=f"outcome:WIN:{signal_id}"),
                        InlineKeyboardButton("LOSS", callback_data=f"outcome:LOSS:{signal_id}"),
                        InlineKeyboardButton("DRAW", callback_data=f"outcome:DRAW:{signal_id}"),
                    ],
                    [InlineKeyboardButton("Analyze again", callback_data="analyze")],
                    [InlineKeyboardButton("Change pair", callback_data="back:pairs")],
                ]
            )
            await query.message.reply_text(message, reply_markup=keyboard)

        except Exception as exc:
            logger.exception("Analysis failed")
            await query.message.reply_text(
                f"⚠️ Analysis unavailable — NO TRADE.\n\n{exc}\n\n"
                "No signal was generated because reliable fresh data was not confirmed.",
                reply_markup=analyze_keyboard(),
            )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Commands:\n/start - choose pair and timeframe\n/help - show this help\n\n"
        "The bot only analyzes data. It does not place trades."
    )


def main():
    if not TELEGRAM_TOKEN:
        raise RuntimeError("TELEGRAM_TOKEN is missing from Railway Variables.")
    if not TWELVE_DATA_API_KEY:
        raise RuntimeError("TWELVE_DATA_API_KEY is missing from Railway Variables.")

    init_db()
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CallbackQueryHandler(handle_button))
    logger.info("Live Forex manual signal analyzer started.")
    app.run_polling()


if __name__ == "__main__":
    main()
