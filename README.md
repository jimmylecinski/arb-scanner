# Prediction-Market Arbitrage: Starter Kit

## 1. What arbitrage is
Each contract pays **$1 if it happens, $0 if it doesn't**. If you can buy *every* possible outcome for less than $1 total (after fees), you get $1 back however things turn out. The gap is your profit.

**Example (two platforms):** "Will the Fed cut rates in December?"
- Kalshi YES ask = $0.55
- Polymarket NO ask = $0.41
- Total = $0.96 â†’ payout $1.00 â†’ **$0.04 profit per pair (4.2%)**, minus fees.

**Example (one platform, the "bundle"):** "Who will win X?" with candidates A, B and C, where exactly one must win.
YES asks are 0.30 + 0.33 + 0.33 = $0.96 â†’ buy one of each â†’ one of them pays $1.

## 2. The honest reality
- **Real arbs are small**, usually 1â€“5%, and they get taken within seconds or minutes by bots.
- **Your money is locked up until the market settles.** 3% over 6 months is about 6%/year, which is roughly what a savings account pays. The scanner shows `annualized_pct` so you can compare.
- **The #1 way people lose money is a "fake arb":** the two markets *look* the same but have different rules. The first scan found dozens of these, for example:
  - Kalshi: "Will Newsom **win a state** in the primaries?" vs Polymarket: "Will Newsom **win the nomination**?" These are different questions, so you could lose on both sides.
  - Kalshi lists only 8 options for "51st state", but "none of them" can also happen, so buying every YES isn't guaranteed to pay.
- Before you trade: **read the full rules on both sites** (the resolution source, the deadline, and edge cases like ties, cancellations or delays).

## 3. Your setup
- **Robinhood alone is not enough for cross-platform arbs.** Most Robinhood event contracts are routed to Kalshi, so you'd be trading against the same order book. Robinhood now also routes some markets to its own exchange (Rothera), ForecastEX and others.
- **With Robinhood alone** you can still use **bundle arbs** (section 1, one platform) on Kalshi-routed markets.
- **For cross-platform arbs**, open a second account: **Polymarket US** and/or **Kalshi directly** (both are 18+).
- **Keep money on both sides.** You must place both legs right away, so you can't wait for a deposit to clear.

## 4. Running the scanner
It only *reads* public prices. It never logs in and never trades. It reports arbs of **2%+ that settle within 8 days**, plus bigger ones (**5%+**) that settle within **30 days**, since those tie up your money longer.

Open PowerShell in this folder and run:
```
python scanner.py             # markets settling within 8 days (about 5 minutes)
python scanner.py --days 2    # tighter window
python scanner.py --notify    # also push new finds to your phone (needs NTFY_TOPIC set)
```
It checks three kinds of arb:
- **bundle:** buy every outcome of one Kalshi event.
- **game:** NBA/NFL/NHL/MLB/college games on Kalshi vs **Polymarket US**, matched by team and date (reliable).
- **other:** yes/no questions matched by title against *international* Polymarket. Off by default (`USE_POLY_INTL = False`), since you can't trade there.

Results are saved as CSV files (they open in Excel) in the `results` folder.

**Platforms checked:** Kalshi/Robinhood and **Polymarket US** (its public price feed at gateway.polymarket.us, with each market's own fee rate). (Crypto.com game prices are switched off with `USE_CRYPTO_GAMES = False`: its sports prices aren't tradeable for you.)

**Automatic scans** run in the cloud on GitHub, so your laptop can be off:
| workflow | how often | what it checks |
|---|---|---|
| `scan-games.yml` | every 10 min, and **every 30 seconds while games are live** | games on Kalshi/Robinhood and Polymarket, including games in progress |
| `scan.yml` | every hour | everything: games, bundles, other yes/no markets (about 11 minutes) |

**Alerts:** each one says how to split $10 across the legs (change `STAKE_BUDGET` in `scanner.py`) and has an **Open Kalshi** and an **Open Polymarket** button that go straight to that game. A game arb is only sent if it's still there on a second scan about 30 seconds later, which filters out most gaps caused by one site updating late.

**Live games:** price gaps open most often mid-game, when one site reacts to a score faster than the other. Alerts for these start with **LIVE**. They can vanish within seconds, so re-check both prices before you buy, and skip it if either side has moved.
New finds go to your phone through the ntfy app. The same arb is only re-sent after 6 hours, and anything marked SUSPICIOUS is never sent.
Your ntfy channel name is stored only as a GitHub secret called `NTFY_TOPIC`. **Never put it in a file in this repo**, because the repo is public.

**How to read a row:**
| column | meaning |
|---|---|
| verdict | `SUSPICIOUS` = profit too large to be real; almost always a mismatch |
| cost_after_fees | what one $1 payout costs you |
| profit_pct | return if it settles as planned |
| annualized_pct | that return per year, given how long your money is locked up |
| max_sets_at_best_price | how many you can buy before the price gets worse |

You can change the settings at the top of `scanner.py`: the minimum profit, the fees, and how strict the matching is.

## 4b. Undervalued heavy favorites (not arbitrage)
The games scan also looks for teams with **at least an 85% fair chance to win** whose price on Kalshi/Robinhood or Polymarket US (after fees) is clearly **below** that chance. The code is in `favorites.py`.

- **Fair chance before the game:** DraftKings' moneyline (from ESPN's free data) with the bookmaker's margin removed by the "power" method (weight 3), blended with ESPN's matchup model (weight 1).
- **Fair chance during the game:** ESPN's live win probability. The pre-game line is out of date by then.
- **Flagged only if:** the fair chance is 85%+, every source on its own rates the team above your all-in price, the gap is at least 3 points (5 live), and the market price is between 70¢ and 97¢. A gap over 15 points is treated as bad data.
- **Ranked by expected return.** At most 3 are sent per scan. Live ones must also show up in two scans in a row.

**This is betting, not arbitrage.** If the favorite loses, you lose your whole stake. An 85% favorite loses about 1 game in 7; a 95% favorite loses about 1 in 20. A single loss wipes out the profit from many wins. It only comes out ahead over many bets, and only if these fair chances are more accurate than the market. When first tested, prediction-market prices for 85%+ favorites were within about 1 point of DraftKings on average, so real gaps of 3+ points are uncommon.

## 5. Checklist before every trade
1. Open both markets. Are they **the exact same question, deadline and resolution source**?
2. Re-check **live** prices. The scanner's numbers may already be old.
3. Is there enough size at that price on **both** sides?
4. Work out fees on both sides (Kalshi's fee is highest near 50Â¢; Robinhood adds about $0.01 per contract).
5. Is the annualized return worth tying up the money?
6. Place the **thinner / less liquid leg first**, then the other right away.
7. Write it down: date, both prices, size, fees, settle date.

## 6. Prices and fees used (estimates; verify them yourself)
- Kalshi taker fee â‰ˆ `ceil(0.07 Ã— contracts Ã— P Ã— (1âˆ’P))`. Resting (maker) orders are often cheaper.
- Robinhood â‰ˆ $0.01 per contract commission.
- Polymarket prices come from **Polymarket US**. Its taker fee is `coefficient × P × (1−P)` per contract; the scanner reads the coefficient from each market (0.11 at the time of writing).

Nothing here is financial advice; it's a tool and an explanation of how the math works. Taxes apply to winnings, so keep records.
