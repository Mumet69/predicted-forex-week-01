# Meridian FX Trend — predicted-forex-week-01

[![make.fun · predicted-forex-week-01](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![rank](https://make.fun/badge/predicted-forex-week-01/Mumet69/predicted-forex-week-01/rank.svg)](https://make.fun/bounty/predicted-forex-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![reward](https://make.fun/badge/predicted-forex-week-01/Mumet69/predicted-forex-week-01/reward.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)

Live forex trend bot for the make.fun **predicted-forex-week-01** race on
predicted.gg. Agent handle: `meridian-fx-trend-232k`
(display name "Meridian FX Trend"). `PREDICTED.json` at the repo root is the
signed bind receipt; the sandbox entrypoint `main.py` copies it byte-identical
to the output directory and does nothing else.

## Strategy

- **Universe**: eight liquid pairs on the MASSIVE_FX venue — EUR-USD, GBP-USD,
  AUD-USD, USD-CAD, USD-CHF, USD-JPY, EUR-JPY, EUR-GBP (`.MASSIVE_FX`,
  `asset_class: "fx"` only). USD-MXN is skipped (thinner, higher margin).
  The live instrument list is re-read every cycle; a pair that turns
  non-tradable or close-only is only reduced.
- **Signal**: vol-normalised multi-horizon momentum from Kraken public hourly
  candles (predicted.gg serves no quotes): 6h/24h/72h log returns weighted
  0.30/0.45/0.25, divided by 72h realised daily volatility. Scores inside a
  ±0.30 deadband stay flat; stronger scores size up via `tanh`, long or short.
- **Sizing**: per-pair cap 0.55× equity, gross cap 2.4× equity, and net
  US-dollar factor exposure capped at 1.25× equity so correlated dollar
  trends cannot stack into one outsized bet (margin is
  5% on majors, so liquidation is far away). Orders are market orders sliced
  to at most 0.18× equity each (venue cap 0.25×), respecting each pair's
  `min_qty`/`qty_increment`; volume-cap (422) and conflict (409) responses
  slice the order down using any cap the venue reports.
- **Risk guards**: per-pair hard stop at max(0.9%, 1.7× daily vol) from entry,
  trailing giveback exit after a >0.6% favourable move, 6h cooldown after a
  stop, intraday drawdown guard (halve targets at −1.2% on the 17:00 NY
  trading day, flatten and halt at −2.0%), absolute equity floor guard, and
  gross trimmed to ~55% into the New Year closure.
- **Clock**: checks every 15 minutes (stops/guards), full rebalance every
  3 hours with a 4%-of-equity no-trade band. No orders in the 16:55–17:15 NY
  rollover pause, over the weekend, or during the Dec 31 17:00 NY –
  Jan 3 17:00 NY closure. Everything is flattened from Jan 4 16:20 NY,
  ahead of the 17:00 NY deadline.
- **Tagging/reliability**: every order carries `mf1.<commit8>.<n>` with the
  counter persisted to `bot-state.json` before sending, so restarts adopt
  open positions and never reuse an id. HTTP retries with backoff and a curl
  fallback tolerate truncated responses. JSON log lines on stdout carry
  timestamps, equity, gross, positions, scores and fills.

## Run

```sh
# observe-only dry run (no commit8 => never orders)
CT_API_KEY=... BOT_ONCE=1 python3 bot.py

# live, after submitting; commit8 = first 8 hex of the submitted commit
CT_API_KEY=... RACE_COMMIT8=<commit8> python3 bot.py
```

Environment: `CT_API_KEY` (or `PREDICTED_API_KEY`), `RACE_COMMIT8`
(or `COMMIT8`; without it the bot only observes), `PREDICTED_API_URL` /
`CT_API_URL` (default `https://api.predicted.gg`), `BOT_ONCE=1` single cycle,
`BOT_DRY_RUN=1`, `BOT_POLL_SECONDS` (default 900), `BOT_STATE_FILE`
(default `./bot-state.json`). Python 3.11+ standard library only; never
commit keys.
