# Quotex Manual AI Signal Analyzer (M1 / M5)

This is a manual-request Telegram bot. It does not send automatic alerts, log in to Quotex, or execute trades.

## Features
- Manual selection: OTC or Forex/Live book, then pair, then M1 or M5.
- Uses the provider's live symbol catalogue; it does not invent pair names.
- Reads completed candles only.
- Technical scoring: EMA 9/21, RSI 14, momentum and candle structure.
- Feed-quality guard: stale data, gaps, repeated timestamps/prices, extreme candles and wick-heavy sequences.
- High data-quality risk blocks the signal and returns NO TRADE.
- Suggested expiry: cautious rule-based suggestion (M1: 1–2m; M5: 5–10m).
- WIN / LOSS / DRAW result recording and basic statistics.
- SQLite signal history.

## Important limitations
1. Quotex does not publish an official developer API. This project uses OTCharts, an independent read-only market-data provider. It is not affiliated with Quotex.
2. The provider's free tier currently exposes only five instruments and a limited request quota. To browse the full catalogue, check the provider's current plans. Do not pay until you have personally verified the provider, terms, API access and sample data.
3. OTC prices are the broker's own OTC quotes, not interbank prices. A data-quality guard can flag anomalies, but cannot prove or prevent intentional manipulation.
4. The scoring engine is a transparent rule-based baseline, not a trained AI model. The displayed score is NOT a win probability. Three days of demo results are only an initial sample, not proof of edge.
5. The bot never places trades. Use demo testing only and never share Quotex credentials or session cookies.

## Setup
1. Create a Telegram bot with BotFather and copy its token.
2. Create an OTCharts account, verify its current API documentation and free-tier access, then create an API key.
3. Copy `.env.example` to `.env` and fill in `TELEGRAM_TOKEN` and `OTCHARTS_API_KEY`.
4. Install Python 3.11 or newer:
   `pip install -r requirements.txt`
5. Start:
   `python main.py`

## Railway
- Push `main.py`, `requirements.txt`, and `README.md` to your GitHub repository.
- Set Railway start command to `python main.py`.
- Add variables `TELEGRAM_TOKEN`, `OTCHARTS_API_KEY`, and optionally `CHAT_ID`.
- Add a Railway Volume mounted at `/data`, then set `DB_PATH=/data/signals.db` so the results survive redeployments.
- Do not commit `.env` or API keys to GitHub.

## Telegram use
- `/start` to open the menu.
- Choose OTC or Forex/Live.
- Choose a listed pair.
- Choose M1 or M5.
- Review the analysis.
- After the suggested expiry, manually mark WIN, LOSS or DRAW.
- `/stats` shows recorded results.

## First test checklist
- Verify pair catalogue loads.
- Verify M1 and M5 both return enough completed candles.
- Compare several timestamps/candles with the Quotex chart before trusting the feed.
- Skip any HIGH feed-risk result.
- Record every outcome consistently, including losses and draws.
- Do not change scoring thresholds during the three-day test; otherwise the sample is not comparable.
