"""
Manual Quotex market-analysis Telegram bot.
Read-only market data. It never logs into Quotex or places trades.
"""
import asyncio
import logging
import os
import sqlite3
import statistics
from datetime import datetime, timezone
from typing import Any

from dotenv import load_dotenv
from otcharts import Client
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, ContextTypes
)

load_dotenv()

TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
OTCHARTS_API_KEY = os.getenv("OTCHARTS_API_KEY", "").strip()
ALLOWED_CHAT_ID = os.getenv("CHAT_ID", "").strip()
DB_PATH = os.getenv("DB_PATH", "signals.db")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)
log = logging.getLogger("quotex-bot")

if OTCHARTS_API_KEY:
    os.environ["OTCHARTS_API_KEY"] = OTCHARTS_API_KEY

client = Client() if OTCHARTS_API_KEY else None

TIMEFRAMES = {"M1": 60, "M5": 300}
PAGE_SIZE = 18


def db():
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        CREATE TABLE IF NOT EXISTS signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            symbol TEXT NOT NULL,
            market TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            direction TEXT NOT NULL,
            confidence INTEGER NOT NULL,
            expiry_minutes INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            result TEXT
        )
    """)
    con.commit()
    return con


def allowed(update: Update) -> bool:
    if not ALLOWED_CHAT_ID:
        return True
    return str(update.effective_chat.id) == ALLOWED_CHAT_ID


def value(obj: Any, key: str, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def candle_dict(bar):
    return {
        "time": value(bar, "time"),
        "open": float(value(bar, "open")),
        "high": float(value(bar, "high")),
        "low": float(value(bar, "low")),
        "close": float(value(bar, "close")),
    }


def ema(values, period):
    if len(values) < period:
        return None
    alpha = 2 / (period + 1)
    result = values[0]
    for x in values[1:]:
        result = alpha * x + (1 - alpha) * result
    return result


def rsi(values, period=14):
    if len(values) <= period:
        return None
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(x, 0) for x in changes[-period:]]
    losses = [abs(min(x, 0)) for x in changes[-period:]]
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def quality_check(candles, interval):
    """Flags suspicious feed behaviour; it cannot prove intentional manipulation."""
    if len(candles) < 60:
        return "HIGH", ["Insufficient candle history (need at least 60 completed candles)"]

    flags = []
    times = []
    for c in candles[-60:]:
        try:
            t = c["time"]
            if isinstance(t, datetime):
                t = t.timestamp()
            times.append(float(t))
        except Exception:
            flags.append("Candle timestamps are missing or invalid")
            break

    if len(times) >= 2:
        gaps = [times[i] - times[i - 1] for i in range(1, len(times))]
        if any(g <= 0 for g in gaps):
            flags.append("Duplicate or out-of-order candle timestamps")
        if any(g > interval * 2.5 for g in gaps):
            flags.append("Large gaps in candle history")

        age = datetime.now(timezone.utc).timestamp() - times[-1]
        if age > interval * 3:
            flags.append("Latest candle data is stale")

    sample = candles[-60:]
    ranges = [max(c["high"] - c["low"], 0.0) for c in sample]
    positive_ranges = [x for x in ranges if x > 0]
    median_range = statistics.median(positive_ranges) if positive_ranges else 0

    if median_range:
        for c, candle_range in zip(sample, ranges):
            if candle_range > median_range * 8:
                flags.append("Extreme one-candle price spike detected")
                break

    flat_closes = 0
    for i in range(len(sample) - 1, 0, -1):
        if sample[i]["close"] == sample[i - 1]["close"]:
            flat_closes += 1
        else:
            break
    if flat_closes >= 8:
        flags.append("Repeated unchanged closing prices detected")

    wick_anomalies = 0
    for c in sample[-10:]:
        rng = c["high"] - c["low"]
        if rng <= 0:
            continue
        body = abs(c["close"] - c["open"])
        if (rng - body) / rng > 0.94:
            wick_anomalies += 1
    if wick_anomalies >= 5:
        flags.append("Unusually wick-heavy recent candles")

    if len(flags) >= 2:
        return "HIGH", flags
    if flags:
        return "MEDIUM", flags
    return "LOW", ["No major feed-quality anomaly detected"]


def analyze(candles, timeframe):
    closes = [c["close"] for c in candles]
    last = candles[-1]
    prev = candles[-2]
    e9 = ema(closes[-80:], 9)
    e21 = ema(closes[-100:], 21)
    rv = rsi(closes, 14)

    if e9 is None or e21 is None or rv is None:
        return {"direction": "NO TRADE", "confidence": 0, "reasons": ["Not enough data"]}

    score = 0
    reasons = []

    if e9 > e21:
        score += 20
        reasons.append("Short EMA is above long EMA")
    elif e9 < e21:
        score -= 20
        reasons.append("Short EMA is below long EMA")

    if closes[-1] > e9:
        score += 12
        reasons.append("Price is above short EMA")
    elif closes[-1] < e9:
        score -= 12
        reasons.append("Price is below short EMA")

    if rv >= 54:
        score += 12
        reasons.append(f"RSI bullish ({rv:.1f})")
    elif rv <= 46:
        score -= 12
        reasons.append(f"RSI bearish ({rv:.1f})")
    else:
        reasons.append(f"RSI neutral ({rv:.1f})")

    momentum = closes[-1] - closes[-6]
    if momentum > 0:
        score += 12
        reasons.append("Recent momentum is positive")
    elif momentum < 0:
        score -= 12
        reasons.append("Recent momentum is negative")

    body = last["close"] - last["open"]
    if body > 0 and last["close"] > prev["high"]:
        score += 18
        reasons.append("Bullish candle closed above previous high")
    elif body < 0 and last["close"] < prev["low"]:
        score -= 18
        reasons.append("Bearish candle closed below previous low")
    elif body > 0:
        score += 5
        reasons.append("Latest completed candle is bullish")
    elif body < 0:
        score -= 5
        reasons.append("Latest completed candle is bearish")

    recent = candles[-20:]
    recent_ranges = [max(c["high"] - c["low"], 0) for c in recent]
    avg_range = sum(recent_ranges) / max(len(recent_ranges), 1)
    if avg_range > 0 and (last["high"] - last["low"]) > avg_range * 3.5:
        return {
            "direction": "NO TRADE", "confidence": 0,
            "reasons": reasons + ["Latest candle range is unusually large; wait for stability"]
        }

    if abs(score) < 28:
        direction = "NO TRADE"
    else:
        direction = "CALL" if score > 0 else "PUT"

    confidence = min(92, 50 + int(abs(score) * 0.65))
    if direction == "NO TRADE":
        confidence = min(confidence, 55)

    # Expiry is a cautious recommendation, not a guarantee.
    if timeframe == "M1":
        expiry = 2 if abs(score) >= 55 else 1
    else:
        expiry = 10 if abs(score) >= 55 else 5

    return {
        "direction": direction,
        "confidence": confidence,
        "expiry": expiry,
        "reasons": reasons,
        "rsi": rv,
        "ema9": e9,
        "ema21": e21,
    }


async def fetch_symbols(book):
    if client is None:
        raise RuntimeError("OTCHARTS_API_KEY is not configured")
    return await asyncio.to_thread(client.symbols, book)


async def fetch_candles(book, symbol, tf_seconds):
    if client is None:
        raise RuntimeError("OTCHARTS_API_KEY is not configured")
    raw = await asyncio.to_thread(
        client.candles, book, symbol, tf=tf_seconds, limit=120
    )
    candles = [candle_dict(x) for x in raw]
    candles.sort(key=lambda x: float(x["time"].timestamp() if isinstance(x["time"], datetime) else x["time"]))
    # Exclude the currently forming candle if its timestamp is in the current interval.
    now = datetime.now(timezone.utc).timestamp()
    completed = []
    for c in candles:
        t = c["time"].timestamp() if isinstance(c["time"], datetime) else float(c["time"])
        if t + tf_seconds <= now + 2:
            completed.append(c)
    return completed


def symbol_label(s):
    sym = value(s, "symbol", "")
    name = value(s, "name", sym)
    return str(sym), str(name)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    keyboard = [
        [InlineKeyboardButton("OTC pairs", callback_data="BOOK|quotex"),
         InlineKeyboardButton("Forex / Live pairs", callback_data="BOOK|quotex_live")],
        [InlineKeyboardButton("My statistics", callback_data="STATS")]
    ]
    await update.message.reply_text(
        "🤖 QUOTEX AI SIGNAL ANALYZER\n\n"
        "Manual mode: choose a market, pair and timeframe, then request analysis.\n"
        "No automatic alerts and no trade execution.\n\n"
        "Choose market:",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "/start — open menu\n/pairs — browse available pairs\n/stats — signal results\n\n"
        "Signals are analysis only. OTC price feeds are independent and cannot "
        "prove or prevent broker-side manipulation. High-risk or stale data is blocked."
    )


async def pairs_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    keyboard = [
        [InlineKeyboardButton("OTC pairs", callback_data="BOOK|quotex")],
        [InlineKeyboardButton("Forex / Live pairs", callback_data="BOOK|quotex_live")]
    ]
    await update.message.reply_text("Select market:", reply_markup=InlineKeyboardMarkup(keyboard))


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    await send_stats(update.effective_chat.id, context)


async def send_stats(chat_id, context):
    con = db()
    rows = con.execute(
        "SELECT result, COUNT(*) FROM signals WHERE user_id=? AND result IS NOT NULL GROUP BY result",
        (chat_id,)
    ).fetchall()
    total = sum(r[1] for r in rows)
    counts = {r[0]: r[1] for r in rows}
    wins, losses, draws = counts.get("WIN", 0), counts.get("LOSS", 0), counts.get("DRAW", 0)
    decided = wins + losses
    rate = (wins / decided * 100) if decided else 0
    con.close()
    await context.bot.send_message(
        chat_id,
        f"📊 YOUR TEST RESULTS\n\nWIN: {wins}\nLOSS: {losses}\nDRAW: {draws}\n"
        f"Recorded outcomes: {total}\nWin rate (excluding draws): {rate:.1f}%\n\n"
        "A small sample is not proof of long-term accuracy."
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not allowed(update):
        await query.edit_message_text("Access not allowed.")
        return

    data = query.data or ""

    if data.startswith("BOOK|"):
        book = data.split("|", 1)[1]
        try:
            symbols = await fetch_symbols(book)
        except Exception as exc:
            log.exception("Pair catalogue error")
            await query.edit_message_text(
                f"Could not load pair catalogue: {type(exc).__name__}: {exc}\n"
                "Check OTCHARTS_API_KEY and your provider plan."
            )
            return

        pairs = []
        for item in symbols:
            sym, name = symbol_label(item)
            if sym:
                pairs.append((sym, name))
        pairs.sort(key=lambda x: x[1].lower())
        context.user_data["pairs"] = pairs
        context.user_data["book"] = book
        context.user_data["page"] = 0
        await show_pair_page(query, context)
        return

    if data.startswith("PAGE|"):
        page = int(data.split("|")[1])
        context.user_data["page"] = page
        await show_pair_page(query, context)
        return

    if data.startswith("PAIR|"):
        symbol = data.split("|", 1)[1]
        context.user_data["selected_symbol"] = symbol
        keyboard = [[
            InlineKeyboardButton("1 Minute (M1)", callback_data="TF|M1"),
            InlineKeyboardButton("5 Minutes (M5)", callback_data="TF|M5")
        ]]
        await query.edit_message_text(
            f"Selected: {symbol}\nChoose analysis timeframe:",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
        return

    if data.startswith("TF|"):
        tf = data.split("|", 1)[1]
        symbol = context.user_data.get("selected_symbol")
        book = context.user_data.get("book")
        if not symbol or tf not in TIMEFRAMES or not book:
            await query.edit_message_text("Selection expired. Use /start again.")
            return
        await query.edit_message_text(f"Analysing {symbol} on {tf}... please wait.")
        await run_analysis(query, context, book, symbol, tf)
        return

    if data.startswith("RESULT|"):
        parts = data.split("|")
        if len(parts) != 3:
            return
        signal_id, result = int(parts[1]), parts[2]
        if result not in {"WIN", "LOSS", "DRAW"}:
            return
        con = db()
        row = con.execute(
            "SELECT user_id, result FROM signals WHERE id=?", (signal_id,)
        ).fetchone()
        if not row or row[0] != query.from_user.id:
            con.close()
            await query.edit_message_text("Signal record not found for your account.")
            return
        if row[1] is not None:
            con.close()
            await query.edit_message_text("This signal result has already been recorded.")
            return
        con.execute("UPDATE signals SET result=? WHERE id=?", (result, signal_id))
        con.commit()
        con.close()
        await query.edit_message_text(f"Result saved: {result} ✅")
        return

    if data == "STATS":
        await send_stats(query.message.chat_id, context)
        return


async def show_pair_page(query, context):
    pairs = context.user_data.get("pairs", [])
    page = context.user_data.get("page", 0)
    total_pages = max(1, (len(pairs) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    context.user_data["page"] = page
    chunk = pairs[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    keyboard = []
    for i in range(0, len(chunk), 2):
        row = []
        for sym, name in chunk[i:i + 2]:
            label = name[:28]
            row.append(InlineKeyboardButton(label, callback_data=f"PAIR|{sym}"))
        keyboard.append(row)
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅ Previous", callback_data=f"PAGE|{page-1}"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("Next ➡", callback_data=f"PAGE|{page+1}"))
    if nav:
        keyboard.append(nav)
    await query.edit_message_text(
        f"Available pairs: {len(pairs)}\nPage {page+1}/{total_pages}\nSelect a pair:",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def run_analysis(query, context, book, symbol, timeframe):
    interval = TIMEFRAMES[timeframe]
    try:
        candles = await fetch_candles(book, symbol, interval)
        if len(candles) < 60:
            await context.bot.send_message(
                query.message.chat_id,
                f"⛔ NO TRADE\nOnly {len(candles)} completed candles received; at least 60 are required."
            )
            return

        risk, flags = quality_check(candles, interval)
        result = analyze(candles, timeframe)

        if risk == "HIGH":
            result["direction"] = "NO TRADE"
            result["confidence"] = 0

        market = "OTC" if book == "quotex" else "FOREX / LIVE"
        created = datetime.now(timezone.utc).isoformat()
        con = db()
        cur = con.execute(
            """INSERT INTO signals
            (user_id,symbol,market,timeframe,direction,confidence,expiry_minutes,created_at)
            VALUES (?,?,?,?,?,?,?,?)""",
            (query.from_user.id, symbol, market, timeframe, result["direction"],
             result["confidence"], result.get("expiry", 1), created)
        )
        signal_id = cur.lastrowid
        con.commit()
        con.close()

        direction = result["direction"]
        emoji = "🟢" if direction == "CALL" else "🔴" if direction == "PUT" else "🟡"
        lines = [
            "🤖 QUOTEX AI ANALYSIS",
            f"Pair: {symbol}",
            f"Market: {market}",
            f"Timeframe: {timeframe}",
            f"Signal: {emoji} {direction}",
            f"Analysis score: {result['confidence']}/100 (not a win probability)",
            f"Suggested expiry: {result.get('expiry', 1)} minute(s)",
            f"Feed-risk check: {risk}",
            "",
            "Analysis:",
        ]
        lines.extend([f"• {x}" for x in result.get("reasons", [])[:6]])
        lines.extend(["", "Feed checks:"])
        lines.extend([f"• {x}" for x in flags])
        if risk == "HIGH":
            lines.extend(["", "Signal blocked because data quality risk is HIGH."])
        elif risk == "MEDIUM":
            lines.extend(["", "Caution: medium data-quality risk; consider skipping."])
        lines.extend([
            "",
            "This is a read-only analysis, not a guaranteed prediction. "
            "OTC prices are provider-recorded broker quotes and cannot be independently "
            "controlled or verified by this bot."
        ])

        keyboard = [[
            InlineKeyboardButton("Record WIN", callback_data=f"RESULT|{signal_id}|WIN"),
            InlineKeyboardButton("Record LOSS", callback_data=f"RESULT|{signal_id}|LOSS"),
            InlineKeyboardButton("DRAW", callback_data=f"RESULT|{signal_id}|DRAW")
        ]]
        await context.bot.send_message(
            query.message.chat_id, "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
    except Exception as exc:
        log.exception("Analysis failed")
        await context.bot.send_message(
            query.message.chat_id,
            f"Analysis failed safely: {type(exc).__name__}: {exc}\n"
            "No signal was issued. Check provider access and logs."
        )


def main():
    if not TOKEN:
        raise SystemExit("Missing TELEGRAM_TOKEN environment variable.")
    if not OTCHARTS_API_KEY:
        raise SystemExit("Missing OTCHARTS_API_KEY environment variable.")
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("pairs", pairs_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CallbackQueryHandler(handle_callback))
    log.info("Manual Quotex signal bot starting")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
