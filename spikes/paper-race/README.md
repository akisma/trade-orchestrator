# Paper race (throwaway spike)

Mechanical strategies racing in one Alpaca **paper** account, to see how each behaves in live
market conditions. This is an experiment harness, not the orchestrator: no tests, no risk layer,
stdlib only. `race.py` hard-codes the paper endpoint and refuses to start without paper keys.

Started 2026-11-25; planned to run through Fri 2026-12-04 (7 sessions; Nov 27 closes at 1pm ET).

## The strategies

| | Rule | Picks |
|---|---|---|
| s3 Overnight rebound | 5 min before the close, buy names down 3%+ since the open; sell at the next open | SOXL 33k, MUU 42k |
| s4 Overnight straddle | 5 min before the close, buy an at-the-money call + put (nearest expiry after the next session); sell 5 min after the next open | MU, DELL: $7.5k premium each |
| s5 Trend scalp | Intraday, both directions. The second or later consecutive step (swings of 0.45% of the open) starts a trend: buy on steps up, short on steps down, tight limit entry. No target; the exit is a stop trailing 1.8% of the open behind the best price, resting at Alpaca. One trend at a time per symbol, flat 6 min before the close. Runs in `scalp.py` | MU, $140k a trade (about 200 shares). SNDK and IREN also passed the study and can be added in `race.SCALP` |
| s6 MU options twin | On each s5 MU entry, also buy at-the-money calls (up) or puts (down), one contract per ~50 shares, nearest expiry that is not today; sell when the share trade ends | MU options |

Retired on Dec 1 2026 after losing on each of four sessions: s1 (buy SOXS, SQQQ, MUD at the open, hold to
the close) and s2 (at 10:00 short names whose first 30 minutes were red). Their code is still in `race.py`
with empty pick lists. From Nov 25 to Dec 1, s5 used a fixed target and stop of 0.9% on MU only.

s5 also writes an alert for every trend start and end to `state/alerts.log`, tracked on polled prices so it
does not depend on the paper fill. Set `SLACK_WEBHOOK_URL` in `.env` to have the runner post alerts to Slack.
`python3 spikes/paper-race/scalp.py replay 2026-12-01` prints what the alerts would have been on a past day.

The s5 exit comes from a 35-session hindsight study (Oct 13 – Dec 1 2026): at $40k a trade it made about
+$5.6k on MU, +$18k on SNDK and +$13k on IREN, and lost on SOXL (−$21k) and CRWD (−$12k). The picks are the
names it worked on, so they are flattered. NVDA and cybersecurity names are excluded at the user's request.

## Running it

```
python3 spikes/paper-race/race.py start    # detach and run in the background
python3 spikes/paper-race/race.py status   # runner state + P&L per strategy
python3 spikes/paper-race/race.py plan     # dry run of every event, sends nothing
python3 spikes/paper-race/race.py stop
python3 spikes/paper-race/scalp.py start   # s5 runs as its own background process (stop | test)
```

Log: `spikes/paper-race/state/race.log` (gitignored).

## Known limits

- The runner is a background process. It does not survive a reboot or logout; run `start` again.
- The Mac must be awake at the open, 10:00 and 5 min before the close (ET). `caffeinate` blocks
  idle sleep only; a closed lid still sleeps (this happened on Nov 25 and the close was missed).
  A missed entry is skipped. A missed close is repaired after hours with limit orders if the Mac
  wakes before 8pm ET, otherwise at the next open; both are logged as RECOVERY. Failed events retry
  until their deadline and API calls ride out brief network drops.
- Real-time prices come from the free IEX feed (last trade), which can differ slightly from the
  consolidated price. Fine for deciding red/green, not for pricing limit orders.
- Paper fills ignore liquidity and spreads, so results are optimistic, especially for options and MUD.
- s5's short side showed a thin edge in the six-week study (56% of 319 trades, about $0.29 a share after costs); the long side lost (46% of 293) and neither held at other swing sizes. Both run at the user's direction, to trade the oscillations either way.
- A few sessions cannot separate skill from luck. Read the result as "what happened", not proof.
