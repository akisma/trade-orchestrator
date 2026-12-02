#!/usr/bin/env python3
"""s5/s6: trend scalp on Alpaca PAPER, with alerts. Throwaway spike (paper endpoint only, via race.py).

For each symbol in race.SCALP:
  - Track swings of 0.451% of the day's open in real time (about $3 on MU at $700).
  - Second or later consecutive step up (higher swing low, then a break of the previous swing high) starts an
    UP trend: alert, and buy on paper with a tight limit. The mirror starts a DOWN trend: alert, and short.
  - No profit target. The exit is a stop trailing 1.804% of the open (about $13 on MU) behind the best price
    since entry. On paper it rests at Alpaca as a trailing-stop order, so it holds if this process dies.
  - One trend at a time per symbol; signals during a trend are ignored. No new trends in the last 30 minutes;
    everything is closed 6 minutes before the close.
  - Alerts start 30 minutes before the open (the user trades from about then). Paper orders start at the open.
    Before the open the free data feed is very thin, so those alerts are labelled; a price older than
    2 minutes is never used.

Alerts follow the signal, tracked on polled prices, so they do not depend on whether the paper order filled.
They go to state/alerts.log and, if SLACK_WEBHOOK_URL is set in .env, straight to Slack.

s6: on MU only, each paper share entry is twinned with at-the-money calls (up) or puts (down), nearest expiry
that is not today, sold when the share trade ends.

In a 35-session study (Oct 13 – Dec 1 2026) this exit beat a fixed target on MU, SNDK and IREN and lost on
SOXL and CRWD, so treat it as an experiment, not an edge.

Usage: scalp.py start | stop | replay [YYYY-MM-DD [sip|iex]] | run
"""
import json, os, signal, subprocess, sys, time, traceback, urllib.request
from datetime import datetime, timedelta

import race
from race import ApiError, DATA, ET, STATE, TRADE, api, log, positions, sessions, snapshots

SCALP = race.SCALP                       # symbol -> dollars per paper trade
SWING, TRAIL, LATE = 0.00451, 0.01804, 0.0015   # fractions of the day's opening price
MAX_ENTRIES = 20                         # per symbol per day
POLL = 4                                 # seconds between price checks
TWIN_SYMBOL, SHARES_PER_CONTRACT = "MU", 50   # one at-the-money contract moves about like 50 shares
PRE = timedelta(minutes=30)               # alerts begin this long before the open
STALE = 120                               # seconds; ignore a last trade older than this
PID = STATE / "scalp.pid"
ALERTS = STATE / "alerts.log"
WEBHOOK = race.ENV.get("SLACK_WEBHOOK_URL", "")


class Steps:
    """Real-time swing tracker. feed() returns (side, broken level) when a tick completes the second or
    later consecutive step: side -1 for a step down, +1 for a step up. Otherwise None."""

    def __init__(self, z, anchor):
        self.z, self.anchor, self.dir, self.ext = z, anchor, 0, None
        self.highs, self.lows, self.broke_low, self.broke_high, self.down, self.up = [], [], -1, -1, 0, 0

    def feed(self, h, l):
        z = self.z
        if self.dir == 0:
            if h >= self.anchor + z:
                self.dir, self.ext = 1, h
                self.lows.append(self.anchor)
            elif l <= self.anchor - z:
                self.dir, self.ext = -1, l
                self.highs.append(self.anchor)
        elif self.dir == 1:
            self.ext = max(self.ext, h)
            if l <= self.ext - z:
                self.highs.append(self.ext)
                self.dir, self.ext = -1, l
        else:
            self.ext = min(self.ext, l)
            if h >= self.ext + z:
                self.lows.append(self.ext)
                self.dir, self.ext = 1, h
        found = None
        if self.dir == -1 and self.lows and self.broke_low < len(self.lows) - 1 and l < self.lows[-1]:
            self.broke_low = len(self.lows) - 1
            self.down = self.down + 1 if len(self.highs) >= 2 and self.highs[-1] < self.highs[-2] else 1
            self.up = 0
            if self.down >= 2:
                found = (-1, self.lows[-1])
        if self.dir == 1 and self.highs and self.broke_high < len(self.highs) - 1 and h > self.highs[-1]:
            self.broke_high = len(self.highs) - 1
            self.up = self.up + 1 if len(self.lows) >= 2 and self.lows[-1] > self.lows[-2] else 1
            self.down = 0
            if self.up >= 2:
                found = (1, self.highs[-1])
        return found


class Tracker:
    """The alert logic for one symbol: when a trend starts and when its trailing stop ends it. No orders here."""

    def __init__(self, sym, day_open):
        self.sym, self.steps = sym, Steps(day_open * SWING, day_open)
        self.trail, self.late = day_open * TRAIL, day_open * LATE
        self.trend, self.last_side, self.ref, self.best, self.entries, self.tally = 0, 0, None, None, 0, 0.0

    def tick(self, p, can_enter):
        """Returns ("start", side), ("end", per-share result) or None."""
        found = self.steps.feed(p, p)
        if self.trend:
            if self.trend * (p - self.best) > 0:
                self.best = p
            if self.trend * (p - (self.best - self.trend * self.trail)) <= 0:
                return self.end(p)
            return None
        if found and can_enter and self.entries < MAX_ENTRIES and found[0] * (p - found[1]) <= self.late:
            self.trend, self.last_side, self.ref, self.best = found[0], found[0], p, p
            self.entries += 1
            return ("start", found[0])
        return None

    def end(self, p):
        result = self.trend * (p - self.ref)
        self.tally += result
        self.trend = 0
        return ("end", result)


def say(tr, event, p, eod=False):
    """Turn a tracker event into the alert text."""
    if event[0] == "start":
        side = event[1]
        return (f"{tr.sym} {'UP' if side == 1 else 'DOWN'} trend started at {p:.2f}. {'BUY' if side == 1 else 'SELL / short'} signal. "
                f"Exit trails ${tr.trail:.2f} {'below the high' if side == 1 else 'above the low'}; first stop {p - side * tr.trail:.2f}.")
    return (f"{tr.sym} {'UP' if tr.last_side == 1 else 'DOWN'} trend {'still open near the close' if eod else 'ended'} at {p:.2f}: "
            f"{'SELL' if tr.last_side == 1 else 'COVER'}. Signal to signal {event[1]:+.2f} a share ({event[1] / tr.ref * 100:+.1f}%). "
            f"Today on {tr.sym}: {tr.tally:+.2f} a share.")


def alert(msg):
    STATE.mkdir(exist_ok=True)
    with open(ALERTS, "a") as f:
        f.write(f"{datetime.now(ET):%Y-%m-%d %H:%M:%S} ET  {msg}\n")
    log(f"  ALERT {msg}")
    if WEBHOOK:
        try:
            urllib.request.urlopen(urllib.request.Request(WEBHOOK, data=json.dumps({"text": msg}).encode(),
                                                          headers={"Content-Type": "application/json"}), timeout=10)
        except Exception as e:
            log(f"  slack webhook failed: {e}")


def cid(sym, tag):
    return f"race-s5-{race.today():%Y%m%d}-{sym}-{tag}"


def flatten(sym, tag):
    for o in api("GET", f"{TRADE}/orders", params=dict(status="open", symbols=sym, nested="false")):
        try:
            api("DELETE", f"{TRADE}/orders/{o['id']}")
        except ApiError as e:
            log(f"  s5 {sym} cancel failed: {e}")
    for _ in range(10):  # wait until the cancelled stop has released the shares
        time.sleep(1)
        if not api("GET", f"{TRADE}/orders", params=dict(status="open", symbols=sym)):
            break
    pos = positions().get(sym)
    if not pos:
        return
    qty = float(pos["qty"])
    o = api("POST", f"{TRADE}/orders", body=dict(symbol=sym, qty=str(int(abs(qty))), side="sell" if qty > 0 else "buy", type="market",
                                                 time_in_force="day", client_order_id=cid(sym, tag)))
    log(f"  s5 {sym} FLATTEN {int(abs(qty))} → {o['status']}")


def enter(sym, n, side, price, trail):
    """Paper entry: tight limit, then a trailing stop resting at Alpaca. Returns shares filled (0 if none)."""
    word, exit_word = ("buy", "sell") if side == 1 else ("sell", "buy")
    qty = int(SCALP[sym] // price)
    fits = int(0.9 * float(api("GET", f"{TRADE}/account")["buying_power"]) / price)
    if fits < qty:
        log(f"  s5 {sym} entry {n}: buying power fits {fits} shares, not {qty}")
        qty = fits
    if qty < 5:
        log(f"  s5 {sym} entry {n}: skipped on paper, not enough buying power")
        return 0
    limit = round(price + side * max(0.02, 0.0003 * price), 2)   # never chase further than this
    try:
        o = api("POST", f"{TRADE}/orders", body=dict(symbol=sym, qty=str(qty), side=word, type="limit", limit_price=f"{limit:.2f}",
                                                     time_in_force="day", client_order_id=cid(sym, f"e{n}")))
    except ApiError as e:
        log(f"  s5 {sym} ENTRY FAILED: {e}")
        return 0
    for _ in range(20):
        time.sleep(1)
        o = api("GET", f"{TRADE}/orders/{o['id']}")
        if o["status"] == "filled":
            break
    else:
        try:
            api("DELETE", f"{TRADE}/orders/{o['id']}")
        except ApiError:
            pass
        time.sleep(1.5)
        o = api("GET", f"{TRADE}/orders/{o['id']}")
    filled = int(float(o["filled_qty"] or 0))
    if not filled:
        log(f"  s5 {sym} entry {n}: limit {limit} not filled in 20s, cancelled (the alert still stands)")
        return 0
    fill = float(o["filled_avg_price"])
    try:
        api("POST", f"{TRADE}/orders", body=dict(symbol=sym, qty=str(filled), side=exit_word, type="trailing_stop", trail_price=f"{trail:.2f}",
                                                 time_in_force="day", client_order_id=cid(sym, f"x{n}")))
    except ApiError as e:
        log(f"  s5 {sym} TRAILING STOP FAILED ({e}); closing immediately")
        flatten(sym, f"bail{n}")
        return 0
    log(f"  s5 {sym} ENTRY {n}: {'long' if side == 1 else 'short'} {filled} @ {fill:.2f} | trailing stop ${trail:.2f} behind the best price")
    return filled


def open_twin(n, side, spot, next_session, contracts):
    """s6: at-the-money calls (up) or puts (down) on TWIN_SYMBOL, nearest expiry that is not today."""
    typ = "call" if side == 1 else "put"
    try:
        found = api("GET", f"{TRADE}/options/contracts", params=dict(
            underlying_symbols=TWIN_SYMBOL, status="active", type=typ, limit=1000, strike_price_gte=round(spot * 0.97, 2), strike_price_lte=round(spot * 1.03, 2),
            expiration_date_gte=next_session.isoformat(), expiration_date_lte=(next_session + timedelta(days=10)).isoformat())).get("option_contracts", [])
        exp = min(c["expiration_date"] for c in found)
        c = min((c for c in found if c["expiration_date"] == exp), key=lambda c: abs(float(c["strike_price"]) - spot))
        o = api("POST", f"{TRADE}/orders", body=dict(symbol=c["symbol"], qty=str(contracts), side="buy", type="market", time_in_force="day",
                                                     client_order_id=f"race-s6-{race.today():%Y%m%d}-{c['symbol']}-e{n}"))
        log(f"  s6 TWIN {n}: buy {contracts} {typ}s {c['symbol']} (strike {float(c['strike_price']):g}, exp {exp}) → {o['status']}")
        return c["symbol"]
    except Exception as e:
        log(f"  s6 twin entry failed: {e}")
        return None


def close_twin(symbol, n):
    try:
        for o in api("GET", f"{TRADE}/orders", params=dict(status="open", symbols=symbol)):
            api("DELETE", f"{TRADE}/orders/{o['id']}")
            time.sleep(1)
        pos = positions().get(symbol)
        if not pos:
            return log(f"  s6 twin {symbol}: nothing to sell")
        qty = int(abs(float(pos["qty"])))
        o = api("POST", f"{TRADE}/orders", body=dict(symbol=symbol, qty=str(qty), side="sell", type="market", time_in_force="day",
                                                     client_order_id=f"race-s6-{race.today():%Y%m%d}-{symbol}-x{n}"))
        log(f"  s6 TWIN {n}: sell {qty} {symbol} (bought near {float(pos['avg_entry_price']):.2f}, now {float(pos['current_price']):.2f}) → {o['status']}")
    except Exception as e:
        log(f"  s6 twin exit failed for {symbol}: {e}")


def trade_day(op, cl, next_session):
    trackers, paper, twin = {}, {}, None   # paper[sym] is True while a paper position is open
    twins_ok_from = op + timedelta(minutes=6)   # s4's overnight MU options are sold by race.py at open + 5 min
    if datetime.now(ET) >= twins_ok_from:
        twin = next((s for s, p in positions().items() if p.get("asset_class") == "us_option" and race.option_root(s) == TWIN_SYMBOL), None)
    while True:
        now = datetime.now(ET)
        if now >= cl - timedelta(minutes=6):
            log("s5 end of day: closing trends and flattening")
            snap = snapshots(list(SCALP))
            for sym, tr in trackers.items():
                if tr.trend:
                    p = snap.get(sym, {}).get("price") or tr.best
                    alert(say(tr, tr.end(p), p, eod=True))
                flatten(sym, "flat")
            if twin:
                close_twin(twin, 0)
            return
        try:
            snap, held = snapshots(list(SCALP)), positions()
            for sym in SCALP:
                sn = snap.get(sym, {})
                if sym not in trackers:
                    pre = now < op + timedelta(seconds=90)   # before the open there is no opening price yet: size off the current price
                    ref = sn.get("price") if pre else (sn.get("open") if sn.get("open_is_today") else None)
                    if not ref or (pre and (sn.get("age") or 1e9) > STALE):
                        continue
                    tr = trackers[sym] = Tracker(sym, ref)
                    bars = api("GET", f"{DATA}/v2/stocks/bars", params=dict(symbols=sym, timeframe="1Min", feed=race.data_feed(), limit=10000,
                                                                              start=(op - timedelta(minutes=90) if pre else op).isoformat()))
                    warm = (bars.get("bars") or {}).get(sym, [])
                    if warm:
                        tr.steps = Steps(ref * SWING, warm[0]["o"])
                    for b in warm:  # rebuild today's swings so far; no alerts for the past
                        tr.steps.feed(b["h"], b["l"])
                    sent = [o["client_order_id"] for o in api("GET", f"{TRADE}/orders", params=dict(status="all", after=op.isoformat(), symbols=sym, limit=500))
                            if o["client_order_id"].startswith(cid(sym, "e"))]
                    tr.entries = max([int(c.rsplit("-e", 1)[1]) for c in sent], default=0)
                    paper[sym] = sym in held
                    if paper[sym]:  # restarted mid-trend: pick the alert state back up from the paper position
                        q = float(held[sym]["qty"])
                        tr.trend = tr.last_side = 1 if q > 0 else -1
                        tr.ref, tr.best = float(held[sym]["avg_entry_price"]), float(held[sym]["current_price"])
                    log(f"s5 {sym} live ({'pre-market, ' if now < op else ''}{race.data_feed()} feed): reference {ref:.2f}, swing ${ref * SWING:.2f}, trailing stop ${tr.trail:.2f}, ${SCALP[sym]:,} a trade | "
                        f"warmed up on {len(warm)} bars, {tr.entries} entries already today{', holding a paper position' if paper[sym] else ''}")
                p = sn.get("price")
                if not p or (sn.get("age") or 0) > STALE:
                    continue
                tr = trackers[sym]
                if paper[sym] and sym not in held:
                    paper[sym] = False
                    log(f"  s5 {sym} paper position closed (trailing stop hit)")
                    if twin and sym == TWIN_SYMBOL:
                        close_twin(twin, tr.entries)
                        twin = None
                event = tr.tick(p, now < cl - timedelta(minutes=30))
                if not event:
                    continue
                tag = ""
                if now < op:
                    tag = "PRE-MARKET" + (" (thin free data, check your chart)" if race.data_feed() == "iex" else "") + ": "
                alert(tag + say(tr, event, p))
                if event[0] == "start":
                    if now < op + timedelta(seconds=90):
                        log(f"  s5 {sym}: before the open, alert only, no paper order")
                        continue
                    if paper[sym]:
                        log(f"  s5 {sym}: paper still holds the previous position, no new paper entry")
                        continue
                    filled = enter(sym, tr.entries, event[1], p, tr.trail)
                    paper[sym] = bool(filled)
                    if filled and sym == TWIN_SYMBOL and not twin and now >= twins_ok_from:
                        twin = open_twin(tr.entries, event[1], p, next_session, max(1, round(filled / SHARES_PER_CONTRACT)))
        except Exception:
            log(f"s5 loop error:\n{traceback.format_exc()}")
        time.sleep(POLL)


def run():
    log(f"s5 trend scalp runner started (pid {os.getpid()}): {', '.join(SCALP)}; slack webhook {'on' if WEBHOOK else 'off'}")
    traded = set()
    while True:
        now = datetime.now(ET)
        try:
            sess = next((x for x in sessions() if x[0] == now.date()), None)
        except Exception as e:
            log(f"s5 calendar lookup failed: {e}")
            time.sleep(60)
            continue
        if sess and sess[0] not in traded and sess[1] - PRE <= now < sess[2] - timedelta(minutes=6):
            traded.add(sess[0])
            try:
                trade_day(sess[1], sess[2], next(x[0] for x in sessions() if x[0] > sess[0]))
            except Exception:
                log(f"s5 day failed:\n{traceback.format_exc()}")
                traded.discard(sess[0])
                time.sleep(30)
        else:
            time.sleep(20)


def replay():
    """Feed one day's one-minute bars through the alert logic and print what it would have said. No orders."""
    day = sys.argv[2] if len(sys.argv) > 2 else race.today().isoformat()
    op = datetime.fromisoformat(f"{day}T09:30:00").replace(tzinfo=ET) - PRE
    feed = sys.argv[3] if len(sys.argv) > 3 else ("sip" if day < race.today().isoformat() else race.data_feed())
    print(f"replay {day} from {op:%H:%M} ET on the {feed} feed")
    cl = next((x[2] for x in sessions() if x[0].isoformat() == day), datetime.fromisoformat(f"{day}T16:00:00").replace(tzinfo=ET))
    for sym in SCALP:
        bars = api("GET", f"{DATA}/v2/stocks/bars", params=dict(symbols=sym, timeframe="1Min", start=op.isoformat(), end=cl.isoformat(), feed=feed, limit=10000))
        bars = (bars.get("bars") or {}).get(sym, [])
        if not bars:
            print(f"{sym}: no bars for {day}")
            continue
        tr, last = Tracker(sym, bars[0]["o"]), bars[0]["o"]
        for b in bars:
            t = datetime.fromisoformat(b["t"].replace("Z", "+00:00")).astimezone(ET)
            if t >= cl - timedelta(minutes=6):
                break
            for p in ((b["o"], b["l"], b["h"], b["c"]) if b["c"] >= b["o"] else (b["o"], b["h"], b["l"], b["c"])):
                event = tr.tick(p, t < cl - timedelta(minutes=30))
                if event:
                    print(f"{t:%H:%M} ET  {say(tr, event, p)}")
            last = b["c"]
        if tr.trend:
            print(f"close     {say(tr, tr.end(last), last, eod=True)}")
        shares = SCALP[sym] // bars[0]["o"]
        print(f"   → {sym} {day}: {tr.entries} trends, {tr.tally:+.2f} a share signal to signal = ${tr.tally * shares:+,.0f} on {shares:.0f} shares\n")


def alive():
    try:
        pid = int(PID.read_text())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def start():
    STATE.mkdir(exist_ok=True)
    if alive():
        return print(f"already running (pid {alive()})")
    if os.fork():
        time.sleep(1.5)
        return print(f"started (pid {alive()})")
    os.setsid()
    if os.fork():
        os._exit(0)
    out = open(STATE / "scalp-daemon.log", "a")
    os.dup2(out.fileno(), 1)
    os.dup2(out.fileno(), 2)
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
    PID.write_text(str(os.getpid()))
    subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())])
    run()


def stop():
    pid = alive()
    if not pid:
        return print("not running")
    os.kill(pid, signal.SIGTERM)
    print(f"stopped (pid {pid})")


if __name__ == "__main__":
    {"start": start, "stop": stop, "replay": replay, "run": run}.get(sys.argv[1] if len(sys.argv) > 1 else "", lambda: print(__doc__))()
