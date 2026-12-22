# memebot

A Solana memecoin bot. It follows real traders, snipes new launches, scalps momentum, and
reacts to X posts and news. It starts in **paper mode**: real prices, pretend money.

**Most memecoins go to zero, and this bot has no proven edge.** Use paper mode to find out
whether it makes anything. Only ever fund it with money you can lose completely.

## Start (needs Python 3.11 or newer)

- **Mac or Linux:** run `./start.sh`
- **Windows:** double-click `start.bat`. It offers to install Python if you do not have it.

That installs what it needs, creates your `config.toml` and `.env`, tests every connection and
starts paper trading. It needs no accounts or keys. **Jarvis** opens in your browser at http://127.0.0.1:8777.

The bot must stay on to work. While it is off, nothing watches your stop-losses.

For the other commands, open a second terminal in this folder and first run
`source .venv/bin/activate` (Windows: `.venv\Scripts\activate`).

| Command (`python -m memebot ...`) | What it does |
|---|---|
| `status` | Profit, open positions, which strategies win, why ideas were skipped |
| `discover` | Searches trending coins for traders with a good record, ready to paste into `config.toml` |
| `vet WALLET` | Grades a trader's real on-chain record |
| `backtest` | Replays the bot's past ideas against what prices really did next |
| `research TOKEN` | Runs the safety checks on one token |
| `stop` / `resume` | Pauses / allows new trades. `resume` also resets the total loss limit |
| `sell-all` | Pauses and sells everything (the bot must be running) |

## Jarvis

The control screen shows profit, trades, traders and everything the bot is doing, and it talks.
Type, press a button, or click **Speak** (Chrome and Edge). Try:

- "Are we profitable?" It ignores the 3 luckiest trades, so one big win cannot fool you.
- "Pause", "Resume", "Sell everything" (it asks you to confirm)
- "Follow WALLET as bob" / "Unfollow bob". It checks their record before copying anything.
- "Check TOKEN", "Vet WALLET", "Why did you skip coins?"
- "Watch my wallet ADDRESS" with your **public** Solana address from the fomo app. It shows
  what you hold there and warns you when a coin falls 25% or rises 50%. It cannot trade it.

It understands commands like these; it is not a chatbot. It only answers on your own computer,
and it cannot switch on real money, raise a limit or see a key. When you click Speak, your
browser may send the audio to its maker (Google or Microsoft) to turn it into text.

## News radar

Every hour it looks for coins that match the stories in `stories.toml`, checks each one for red
flags and scores it 1-10 on event size, name match, how early it is and safety. Anything averaging
7 or more **without a serious red flag** becomes a pick, and every pick goes on a scoreboard: a hit
doubled within 7 days, everything else is a miss. Near misses are followed too, which shows whether
the bar is right. After 10 results it starts trusting the more useful parts of the score more.

It only researches and never buys. It does not discover stories by itself: add them to
`stories.toml`, or tell Jarvis "watch for NAME because REASON". See everything with
`python -m memebot radar`, or say "Scan the news".

## Backtest

`python -m memebot backtest`, or tell Jarvis "Run a backtest". It takes every idea the bot had,
also the ones it skipped, fetches the real prices that followed, and replays the trade with the
same selling rules and all costs. No coin is picked with hindsight. It also shows:

- **Coins it turned down:** if those did better than the ones it bought, the safety checks cost money.
- **Honesty check:** what the same trades really made in practice. If the two are far apart, do
  not trust the replay.
- **Other selling rules** (from 30 ideas up), chosen on the older ideas and then tested on newer
  ones. Only that second number means anything.

The bot runs this by itself twice a day. A strategy that loses over 30 or more replayed trades is
**benched**: it stops buying, but its ideas are still recorded and replayed, so it returns by
itself if it starts working. It needs a few hours of practice first, and the free price service is slow, so give it several
minutes. It works from one-minute prices, so it is good at spotting a losing plan and not
precise enough to promise a winning one.

## Trade sizes

The bot picks every size itself, starting around 10% of its balance. It bets more on strategies
that earn, less on ones that lose, and never so little that fees take over 6%. It stops for the
day after losing 30%, and paying in more does not restart it. The SOL amounts in `[risk]` are ceilings it can never raise.

Practice starts with 0.21 SOL (about $12). Change `paper_bankroll_sol` to match your real account.
At this size a trade is about $3 and only two fit at once, so a few losses can end the
account. In practice it is then refilled, and Jarvis tells you how many times that happened.

## Using it with the fomo app

I found no public fomo API, so the bot does not log in to fomo. It works on the blockchain,
where fomo trades happen anyway:

- **Following fomo traders:** put their Solana wallet address under `[[copy.leaders]]` in
  `config.toml`. The bot sees their trades whichever app they use.
  They also have to be copyable: some win only because the price jumps seconds after they buy, so
  the check replays their trades as if you were 15 seconds late and rejects them if that loses.
- **Your money:** use a separate new wallet for the bot and send SOL to it from fomo.
  Exporting your main fomo key would give this program control of everything in that wallet.

Only Solana is supported, not Base, BNB Chain or other networks fomo offers.

## What each part does

| Part | Buys when | Needs |
|---|---|---|
| `copy` | A trader you follow buys, and the price has not run away yet. Sells when they sell | Wallet addresses |
| `snipe` | A pump.fun launch survives its first minute with strong buying | Nothing |
| `scalp` | A liquid trending token has rising price and volume | Nothing |
| `social` | An X account you chose posts a token's contract address | X API credits |
| `news` | A good headline names a linked coin (five are preset). Bad ones trigger a sale | Nothing |

X tickers such as `$WIF` are ignored on purpose, because anyone can create a copycat.

**Learning** means this: the bot tracks the average return of every strategy, trader and X
account, bets more on those that earn, and cuts off those that lose. It is simple statistics,
not a prediction engine.

**Before any buy** the token must have no mint or freeze authority and no hidden tax features,
pass RugCheck and holder limits, and survive a simulated buy-and-sell-back. If a check cannot
be completed, the bot does not buy. These catch common scams, not all of them.

## Going live

1. Run paper mode for a few weeks and read `status`.
2. Get a free Jupiter key and your own RPC URL, and put both in `.env`.
3. Put a new wallet's key in `.env`, and set `LIVE_CONFIRM=I ACCEPT LOSSES`.
4. Set `mode = "live"` in `config.toml`.

Even then, a strategy trades real money only after 100 finished trades, and only if it is still
ahead without its 3 luckiest ones. Until then it stays on paper. Loss limits in `[risk]` stop new trades, but they cannot
guarantee a maximum loss: a token can crash faster than any stop-loss can sell.

Costs are high. In a live-price paper test, buying and at once selling 0.1 SOL of a large
memecoin lost about 6% (roughly half fees and account rent, half assumed slippage). A trade
has to beat that before it earns anything, which is hardest for `scalp`.

## Tests

```
pip install -r requirements-dev.txt
pytest
```
