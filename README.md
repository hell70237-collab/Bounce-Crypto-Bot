# Bounce bot (Deribit TESTNET + Discord + GitHub Actions)

**Testnet only (fake money). One experiment, NOT proven. This is a separate bot from the Sunday/BTC one. Use a separate repo.**

## The rule
Every 15 minutes the bot looks at the last finished candle of BTC, ETH and SOL (real-market prices from Binance or Coinbase, see below):

`drop score = (move of the last 4 hours) / (normal 15-minute volatility of the past 7 days x 4)`

If the score is **-4 or lower** (a drop at least 4x normal size), it **buys** at market (long only, about $100).
Exit: stop 3 "units" below, target 2 units above (a unit = a typical 4-hour move, so the levels adapt to volatility), or a time exit after 4 hours.
One trade at a time per coin. If a signal is more than 30 minutes old (GitHub ran late) it is skipped.

Why 30 minutes: in the backtest a 15-minute-late entry costs nothing, 30 minutes costs about a quarter of the edge, 45+ minutes removes it in 2025-26.

## What the backtest said (read this honestly)
Backtest on BTC+ETH+SOL, costs 0.15% round trip, funding not included:
- before 2025: +1.27% per trade (284 trades). 2025-26: **+0.21% per trade** (129 trades), only ~+0.1% if entered 30 minutes late.
- The edge shrank a lot and the 2025-26 result is **not statistically solid** (95% range -0.27% to +0.68%).
- About 65 trades a year across the three coins, so **6 months is only ~30 trades**. That cannot prove anything. This forward test mainly shows that the live bot behaves like the backtest, and the evidence builds slowly.

## The shadow ledger (the useful part)
Once an hour the bot replays the rule on real candles and writes `shadow_trades.csv`: what the rule **would have done**, for two hold times: `A_4h` (what the bot trades) and `B_12h`. This (1) compares 4h with 12h on the same events without needing a second account, (2) shows whether late/missed entries or testnet quirks cost money. Deribit nets positions per instrument, so the bot can only trade one hold time at a time. To trade the 12h version instead set variable `HOLD_HOURS` to `12`.
Compare `trades.csv` (testnet, real fills) with `shadow_trades.csv` in the daily status and weekly report.

## Files
`bot.py` orders, safety, Discord | `sim_ranges.py` simulated ranges for the weekly report | `strategy.py` the rule (plain Python, matches the backtest trade for trade) | `broker_deribit.py` Deribit connection | `state.json`, `trades.csv`, `shadow_trades.csv` are created by the bot.

## Setup (new repo)
1. test.deribit.com > Account > API > add key (Deribit-generated). Account: read. Trade: read_write. Wallet: read or none. No IP whitelist. (The same key as the other bot works, but the two bots must not trade the same instrument at the same time: see below.)
2. Discord: make a channel (or reuse one) > Edit Channel > Integrations > Webhooks > New Webhook > Copy URL.
3. GitHub: new repo, upload everything, keeping `.github/workflows/bot.yml` (the web uploader can skip folders starting with a dot; if so use Add file > Create new file and name it `.github/workflows/bot.yml`).
4. Settings > Secrets and variables > Actions > **Secrets**: `DERIBIT_CLIENT_ID`, `DERIBIT_CLIENT_SECRET`, `DISCORD_WEBHOOK_URL`
5. Settings > Actions > General > Workflow permissions > **Read and write**.
6. Testnet funds: BTC test coins for BTC-PERPETUAL, test USDC for ETH and SOL.
7. Actions > bounce-bot > Run workflow: `test` (key, instruments, candles, holes in the data, Discord), then `testtrade` (smallest long on each coin, must say OK), then `signal` (shows each coin's current drop score). Then leave it running.

## IMPORTANT: Actions minutes
The schedule (GitHub's own or cron-job.org) runs every 15 minutes = about 2,900 runs a month. A **private** repo only gets about 2,000 free minutes a month in total (across all your private repos, and your other bot uses about 1,500). Options:
- Make this repo **public** (unlimited minutes). Anyone can then read the code and the trade results, never the secrets (those stay in GitHub Secrets). It is fake money.
- Or change the cron to every 30 minutes (`"2,32 * * * *"`) and set variable `MAX_ENTRY_DELAY_MIN` to 45. About 1,440 minutes a month, but entries are later, which the backtest says hurts.
- Or turn off the other bot's busy schedule.

## Reliable trigger (cron-job.org) - recommended
GitHub's own schedule runs late, often by an hour or more, and this bot skips signals older than 30 minutes. A free outside timer starts the bot on time:
- Create a cron-job.org job: URL `https://api.github.com/repos/YOUR_USER/YOUR_REPO/actions/workflows/bot.yml/dispatches`, method POST.
- Headers: `Authorization: Bearer <fine-grained token, Actions: Read and write, this repo only>`, `Accept: application/vnd.github+json`, `Content-Type: application/json`.
- Body: `{"ref":"main","inputs":{"command":"run","coin":"all"}}` (note: this bot's input is called `coin`, not `strategy`).
- Schedule: custom, minutes 2,17,32,47, every hour, every day (timezone does not matter for this job). Turn on failure notifications.
- Keep the GitHub schedule in `bot.yml` as a backup only if the repo is public (unlimited minutes). In a private repo remove the `schedule:` lines, otherwise you pay minutes twice.
- The bot cannot double-enter, so extra runs are harmless.

## Where the candles come from (changed Dec 21, 2026)
Deribit's real site (www.deribit.com) is not reachable from GitHub's servers, so the first version could only see testnet candles and refused to trade ("real-market candles are unreachable"). Now the bot reads the 15-minute candles of the real market from, in this order: Binance public data (data-api.binance.vision, the same source as the backtest), Coinbase public candles, then Deribit's real site. Testnet candles are still never traded. No key is sent to any of these.
- The `test` command shows which source worked per coin, and if one failed it lists the reason (for example `HTTP 451` or `HTTP 403`).
- If ALL real sources are blocked the bot stays quiet and posts "real-market candles are unreachable" with the reasons.
- If Binance works on one run and Coinbase on another, candle prices differ by a few hundredths of a percent. The drop score is a ratio, so signals are almost always the same.
- Orders still go to Deribit TESTNET only. The "slip" column in `trades.csv` compares your testnet fill with the real-market candle, so it also includes the small price gap between testnet and the real market.

## Pass/fail rule (written Dec 2026, do not change it mid-test)
Numbers are for $100 per trade on each of the 3 coins (BTC, ETH, SOL together); the bot's `TRADE_USD` scales them. Total = sum of `net_pnl_usd` in `trades.csv` (real testnet fills, fees included).
Why these lines: a Monte Carlo of the rule on 2025+ data says the expected result is only about +$15 a year (about 70 trades). With NO edge at all, a year finishes above +$30 about 5% of the time and above +$15 about 19% of the time. The test is slow and not very powerful, so the rule is deliberately strict.
- **At 12 months:** total of **+$30 or more** = promising, continue. Total **below $0** = drop. Anything in between = keep going to 24 months.
- **At 24 months:** total of **+$45 or more** = pass (still paper money, not proof). Otherwise drop.
- **Drop at any time** if the worst peak-to-bottom drawdown goes worse than **-$48**, or if a single trade loses more than **-$20** (the backtest worst was -$14; a bigger loss means the stops or fills are not working as modelled).
- Do not change `Z_MIN`, `HOLD_HOURS` (keep 4) or the size during the test.
- The weekly report (Sunday evening New York) has a "Pass/fail test" box: running total, the simulated range for the same number of weeks (if the edge is real, and if it is pure luck), worst drawdown, worst trade and the verdict. The ranges live in `sim_ranges.py`. The clock starts at the first closed trade in `trades.csv`; to set another start add a Variable `TEST_START` (2026-12-21).
- Also compare `trades.csv` with `shadow_trades.csv`: if the real fills are much worse than the shadow ledger, the problem is execution, not the rule.

## Same account as the other bot
Both bots use the same instruments (BTC-PERPETUAL, ETH_USDC-PERPETUAL, SOL_USDC-PERPETUAL). Deribit keeps one net position per instrument, so if the two bots hold positions in the same instrument at the same time, each will think the other's position is foreign or its own. Safest: use a **separate Deribit testnet account** (or a subaccount with its own API key) for this bot.

## Commands (Actions > Run workflow)
`test` | `testtrade` | `signal` current drop scores | `diag` instrument details and order book | `report` | `close` close open trades now | `run` normal cycle (automatic). The coin box: `all`, `btc`, `eth` or `sol`.

## Optional Variables (Settings > Secrets and variables > Actions > Variables)
`TRADE_USD` (100) | `MAX_TOTAL_LOSS_USD` (30, per coin) | `MAX_ENTRY_DELAY_MIN` (30) | `HOLD_HOURS` (4; 12 is the other idea) | `Z_MIN` (4; 5 = rarer, bigger drops) | `TRADING_ENABLED` (true) | `STRATEGIES` (all, or e.g. `btc,eth`) | `BOT_NAME` | `TEST_START` (optional, YYYY-MM-DD)

Changing `HOLD_HOURS` or `Z_MIN` while a trade is open only affects the next trade.

## Notes
- Discord: a daily status (09:00 New York, with each coin's current and lowest drop score and the shadow results), a card when a trade opens or closes, a warning if a signal was missed, and a weekly report on Sunday evening. Quiet days are normal: signals are rare (a couple of dozen a year per coin).
- After a crash the score can stay below -4 for several candles. If a trade closes while the score is still below -4 the bot may buy again right away, exactly like the backtest.
- Stops and targets wait on Deribit (mark price). The time exit happens on the first run after the exit time.
- Results include fees but not funding. Signals use real-market candles; if those can't be reached the bot does not trade (it never trades on testnet candles).
- Each closed trade records the delay after the signal and the price difference versus the signal candle's close, so you can see how much late entries cost.
- Don't trade these instruments by hand on the same test account.
- If an API key stops working (testnet accounts can be reset), make a new key and update the two secrets.
- To stop: run `close`, then Actions > "..." > Disable workflow.
