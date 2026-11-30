"""
Prediction-market arbitrage scanner (read-only; it never places trades).

Looks only at markets that settle soon (default: within 5 days).

1. BUNDLE arbs on Kalshi (also what Robinhood shows for Kalshi-routed contracts):
   In a "pick one winner" event, exactly one outcome pays $1. If the YES asks of all
   outcomes add up to less than $1 after fees, buying one of each locks in a profit.
   (Or buy NO on all N outcomes, which pays N-1 dollars.)

2. GAME arbs, Kalshi vs Polymarket (NBA, NFL, NHL, MLB, college):
   Matched by league + date + team codes, which is reliable.
   Kalshi "Team A wins" YES + Polymarket "Team B" < $1  ->  one of them pays $1.

3. OTHER yes/no markets, Kalshi vs Polymarket, matched by title (less reliable:
   ALWAYS compare the rules on both sites).

Run:   python scanner.py              (5-day window)
       python scanner.py --days 2     (2-day window)
       python scanner.py --notify     (also send new finds to your phone via ntfy)
Phone alerts need the NTFY_TOPIC environment variable set to your private channel name.
"""

import argparse
import csv
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher

# ---------------------------------------------------------------- settings
MAX_DAYS = 5                  # only markets that settle within this many days
MIN_PROFIT_PCT = 2.0         # only report arbs returning at least this % after fees
SUSPICIOUS_PCT = 15.0         # real arbs are small; above this is almost always a mismatch / stale price
KALSHI_FEE_COEF = 0.07        # Kalshi taker fee = ceil(0.07 * contracts * P * (1-P)) to the cent
EXTRA_FEE_PER_CONTRACT = 0.01 # Robinhood charges about $0.01/contract; set 0 if trading on Kalshi directly
POLY_FEE_PCT = 1.0            # cushion for Polymarket fees/slippage (% of cost); verify for Polymarket US
MIN_BID_SUM = 0.85            # bundle check: YES bids must sum to at least this (outcome list complete)
MATCH_THRESHOLD = 0.62        # title matching strictness for non-game markets (0-1)
# --------------------------------------------------------------------------

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
GAMMA = "https://gamma-api.polymarket.com"
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "results")
STATE = os.path.join(HERE, "state", "seen.json")

# Polymarket slug prefix -> Kalshi game series
LEAGUES = {
    "nba": "KXNBAGAME", "nfl": "KXNFLGAME", "nhl": "KXNHLGAME", "mlb": "KXMLBGAME",
    "cbb": "KXNCAAMBGAME", "cfb": "KXNCAAFGAME", "wnba": "KXWNBAGAME",
}
TIE_RISK = {"nfl", "cfb"}     # leagues where a tie/void could break the hedge; read both rule pages

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


def get_json(url, params=None, retries=4):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "arb-scanner/2.0", "Accept": "application/json"})
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception:
            if attempt == retries - 1:
                raise
            time.sleep(2 * (attempt + 1))


def num(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def ok_price(p):
    return 0 < p < 1


def kalshi_cost(price):
    """Price + Kalshi taker fee (rounded up to the cent) + broker fee, for 1 contract."""
    fee = math.ceil(KALSHI_FEE_COEF * price * (1 - price) * 100 - 1e-9) / 100
    return price + fee + EXTRA_FEE_PER_CONTRACT


def poly_cost(price):
    return price * (1 + POLY_FEE_PCT / 100)


def days_until(iso):
    try:
        t = datetime.fromisoformat(str(iso).replace("Z", "+00:00").replace(" ", "T"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return max((t - datetime.now(timezone.utc)).total_seconds() / 86400, 0.01)
    except Exception:
        return None


KALSHI_NAME = "Kalshi/Robinhood"   # Kalshi contracts can be bought on Kalshi or in Robinhood


def row(kind, name, legs, cost, payout, days, size, link, extra=""):
    """legs = list of (platform, what to buy), e.g. [("Kalshi/Robinhood", "YES Minnesota @0.30")]"""
    profit = payout - cost
    pct = profit / cost * 100
    verdict = "SUSPICIOUS - likely mismatch or stale price" if pct > SUSPICIOUS_PCT else "looks real - verify live"
    if extra:
        verdict += f" ({extra})"
    platforms = " + ".join(dict.fromkeys(p for p, _ in legs))
    strategy = "  +  ".join(f"BUY on {p}: {what}" for p, what in legs)
    key = name + "|" + "|".join(f"{p}:{re.sub(r' @[0-9.]+', '', w)}" for p, w in legs)
    return {
        "type": kind, "platforms": platforms, "verdict": verdict, "market": name, "strategy": strategy, "key": key,
        "cost_after_fees": round(cost, 4), "payout": payout, "profit_pct": round(pct, 2),
        "days_to_settle": round(days, 1) if days else "",
        "size_available": size if size not in (None, 0) else "unknown",
        "link": link,
    }


# ---------------------------------------------------------------- data
def fetch_kalshi(max_days):
    max_ts = int(time.time() + max_days * 86400)
    out, cursor = [], None
    while True:
        p = {"status": "open", "limit": 1000, "mve_filter": "exclude", "max_close_ts": max_ts}
        if cursor:
            p["cursor"] = cursor
        d = get_json(f"{KALSHI}/markets", p)
        out.extend(d.get("markets", []))
        cursor = d.get("cursor")
        if not cursor or not d.get("markets"):
            break
        time.sleep(0.1)
    return out


def fetch_poly(max_days):
    now = datetime.now(timezone.utc)
    end = (now + timedelta(days=max_days + 1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    start = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    out, cursor = [], None
    for _ in range(1000):  # up to 100,000 markets
        p = {"closed": "false", "limit": 100, "end_date_min": start, "end_date_max": end}
        if cursor:
            p["after_cursor"] = cursor
        d = get_json(f"{GAMMA}/markets/keyset", p)
        ms = d.get("markets") or []
        out.extend(ms)
        cursor = d.get("next_cursor")
        if not cursor or not ms:
            break
        time.sleep(0.05)
    return [m for m in out if m.get("enableOrderBook") and m.get("active", True)]


def poly_prices(m):
    """(ask for outcome 0, ask for outcome 1). Buying outcome 1 = selling outcome 0 at its bid."""
    ask0, bid0 = num(m.get("bestAsk")), num(m.get("bestBid"))
    a0 = ask0 if ok_price(ask0) else None
    a1 = 1 - bid0 if ok_price(bid0) else None
    return a0, a1


def poly_link(m):
    ev = (m.get("events") or [{}])[0]
    return f"https://polymarket.com/event/{ev.get('slug') or m.get('slug', '')}"


# ---------------------------------------------------------------- 1. bundles
def scan_bundles(kmarkets, max_days):
    by_event = {}
    for m in kmarkets:
        by_event.setdefault(m["event_ticker"], []).append(m)
    found = []
    for et, ms in by_event.items():
        if len(ms) < 2:
            continue
        if sum(num(m.get("yes_bid_dollars")) for m in ms) < MIN_BID_SUM:
            continue
        yes = [num(m.get("yes_ask_dollars")) for m in ms]
        no = [num(m.get("no_ask_dollars")) for m in ms]
        cands = []
        if all(ok_price(p) for p in yes):
            cands.append(("BUY YES ON ALL", sum(kalshi_cost(p) for p in yes), 1.0,
                          min(num(m.get("yes_ask_size_fp")) for m in ms)))
        if all(ok_price(p) for p in no):
            cands.append(("BUY NO ON ALL", sum(kalshi_cost(p) for p in no), len(ms) - 1.0,
                          min(num(m.get("no_ask_size_fp")) for m in ms)))
        for strat, cost, payout, size in cands:
            if (payout - cost) / cost * 100 < MIN_PROFIT_PCT:
                continue
            # only now ask Kalshi whether the outcomes really are "exactly one wins"
            try:
                ev = get_json(f"{KALSHI}/events/{et}").get("event", {})
            except Exception:
                continue
            if not ev.get("mutually_exclusive"):
                continue
            # the event may have more outcomes than the ones closing inside our window
            try:
                allm = get_json(f"{KALSHI}/markets", {"event_ticker": et, "status": "open", "limit": 1000})["markets"]
                if len(allm) != len(ms):
                    continue
            except Exception:
                continue
            days = max((days_until(m.get("close_time")) or 0) for m in ms)
            found.append(row("bundle", ev.get("title", et), [(KALSHI_NAME, f"{strat} ({len(ms)} outcomes)")], cost, payout,
                             days, round(size) if size else None,
                             f"https://kalshi.com/markets/{ev.get('series_ticker', '').lower()}"))
    return found


# ---------------------------------------------------------------- 2. games
def scan_games(kmarkets, poly):
    # index Kalshi game markets: (series, yymmdd, team codes concatenated) -> {team_code: market}
    games = {}
    for m in kmarkets:
        series, _, rest = m["event_ticker"].partition("-")
        if series not in LEAGUES.values():
            continue
        mm = re.match(r"(\d{2}[A-Z]{3}\d{2})([A-Z0-9]+)$", rest)
        if not mm:
            continue
        team = m["ticker"].rsplit("-", 1)[-1]
        games.setdefault((series, mm.group(1), mm.group(2)), {})[team] = m

    found = []
    for p in poly:
        slug = p.get("slug", "")
        mm = re.match(r"([a-z]+)-([a-z0-9]+)-([a-z0-9]+)-(\d{4})-(\d{2})-(\d{2})$", slug)
        if not mm or mm.group(1) not in LEAGUES:
            continue
        outs = json.loads(p.get("outcomes") or "[]")
        if len(outs) != 2:
            continue
        league, t1, t2 = mm.group(1), mm.group(2).upper(), mm.group(3).upper()
        series = LEAGUES[league]
        gdate = datetime(int(mm.group(4)), int(mm.group(5)), int(mm.group(6)))
        game = None
        for shift in (0, 1, -1):  # dates can differ by a day (time zones)
            key = (gdate + timedelta(days=shift)).strftime("%y%b%d").upper()
            game = games.get((series, key, t1 + t2)) or games.get((series, key, t2 + t1))
            if game:
                break
        if not game or t1 not in game or t2 not in game:
            continue
        pa = dict(zip([t1, t2], poly_prices(p)))   # Polymarket ask for each team
        name = f"{p.get('question')}  [{league.upper()}]"
        days = days_until(p.get("endDate"))
        note = "tie/void rules matter" if league in TIE_RISK else ""
        for team, other in ((t1, t2), (t2, t1)):
            k = game[team]
            ky, kn = num(k.get("yes_ask_dollars")), num(k.get("no_ask_dollars"))
            # Kalshi YES team + Polymarket other team
            if ok_price(ky) and pa[other]:
                cost = kalshi_cost(ky) + poly_cost(pa[other])
                if (1 - cost) / cost * 100 >= MIN_PROFIT_PCT:
                    found.append(row("game", name, [(KALSHI_NAME, f"YES {team} wins @{ky:.2f}"),
                                                    ("Polymarket", f"{other} @{pa[other]:.3f}")],
                                     cost, 1.0, days, round(num(k.get("yes_ask_size_fp"))), poly_link(p), note))
            # Kalshi NO team + Polymarket same team
            if ok_price(kn) and pa[team]:
                cost = kalshi_cost(kn) + poly_cost(pa[team])
                if (1 - cost) / cost * 100 >= MIN_PROFIT_PCT:
                    found.append(row("game", name, [(KALSHI_NAME, f"NO on {team} wins @{kn:.2f}"),
                                                    ("Polymarket", f"{team} @{pa[team]:.3f}")],
                                     cost, 1.0, days, round(num(k.get("no_ask_size_fp"))), poly_link(p), note))
    return found


# ---------------------------------------------------------------- 3. other yes/no
STOP = set("will the a an of in on by to be for at is and or before after than more less who what which "
           "does do next".split())
KEY_WORDS = set("win wins run qualify runoff nomination nominee primary primaries state states caucus "
                "resign leave announce visit meet pass approve ban cut hike raise increase decrease "
                "above below over under reach exceed dip lose majority popular electoral".split())


def tokens(s):
    return {w for w in re.findall(r"[a-z0-9]+", s.lower()) if w not in STOP and len(w) > 1}


def names(s):
    words = re.findall(r"[^\W\d_][\w'-]*", s)
    return {w.lower() for w in words[1:] if w[0].isupper() and w.lower() not in STOP}


def similarity(a, b):
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return 0.0
    if set(re.findall(r"\d+(?:[.,]\d+)?", a)) != set(re.findall(r"\d+(?:[.,]\d+)?", b)):
        return 0.0
    if ta & KEY_WORDS != tb & KEY_WORDS or names(a) != names(b) or len(ta ^ tb) > 3:
        return 0.0
    return 0.6 * len(ta & tb) / len(ta | tb) + 0.4 * SequenceMatcher(None, a.lower(), b.lower()).ratio()


def scan_other(kmarkets, poly):
    pm = []
    for p in poly:
        if json.loads(p.get("outcomes") or "[]") != ["Yes", "No"]:
            continue
        if re.match(r"[a-z]+-[a-z0-9]+-[a-z0-9]+-\d{4}-\d{2}-\d{2}", p.get("slug", "")):
            continue  # games handled above
        ya, na = poly_prices(p)
        if ya and na:
            pm.append((p, tokens(p.get("question", "")), ya, na))
    found = []
    for m in kmarkets:
        if m["event_ticker"].split("-")[0] in LEAGUES.values():
            continue
        ky, kn = num(m.get("yes_ask_dollars")), num(m.get("no_ask_dollars"))
        if not (ok_price(ky) and ok_price(kn)):
            continue
        title = m.get("title", "")
        sub = m.get("yes_sub_title") or ""
        if sub and sub.lower() not in title.lower():
            title = f"{title} {sub}"
        tk = tokens(title)
        best, best_s = None, 0
        for p, tp, ya, na in pm:
            if len(tk & tp) < 2:
                continue
            s = similarity(title, p.get("question", ""))
            if s > best_s:
                best, best_s = (p, ya, na), s
        if not best or best_s < MATCH_THRESHOLD:
            continue
        p, ya, na = best
        days = days_until(m.get("close_time"))
        for ks, ps, kp, pp in (("YES", "NO", ky, na), ("NO", "YES", kn, ya)):
            cost = kalshi_cost(kp) + poly_cost(pp)
            if (1 - cost) / cost * 100 >= MIN_PROFIT_PCT:
                legs = [(KALSHI_NAME, f"{ks} @{kp:.2f}"), ("Polymarket", f"{ps} @{pp:.3f}")]
                found.append(row("other", f"K: {title}  |  P: {p.get('question')}", legs, cost, 1.0, days,
                                 None, poly_link(p), f"title match {best_s:.2f} - compare rules"))
    return found


# ---------------------------------------------------------------- alerts
def alert_key(r):
    return r["key"]


def alert_text(r):
    """(title, body) for a phone notification."""
    title = f"{r['profit_pct']}% arb on {r['platforms']}"
    body = (f"{r['market']}\n"
            + "\n".join(f"- {leg}" for leg in r["strategy"].split("  +  ")) + "\n"
            f"Cost ${r['cost_after_fees']} -> pays ${r['payout']} | settles in {r['days_to_settle']}d | "
            f"size {r['size_available']}\n{r['verdict']}")
    return title, body


def notify(rows):
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        print("  (NTFY_TOPIC not set - skipping phone alerts)")
        return
    try:
        with open(STATE, encoding="utf-8") as f:
            seen = json.load(f)
    except Exception:
        seen = {}
    now = time.time()
    seen = {k: t for k, t in seen.items() if now - t < 6 * 3600}   # re-alert after 6 hours
    new = [r for r in rows if alert_key(r) not in seen and not r["verdict"].startswith("SUSPICIOUS")]
    for r in new[:5]:
        title, body = alert_text(r)
        req = urllib.request.Request(f"https://ntfy.sh/{topic}", data=body.encode("utf-8"), method="POST",
                                     headers={"Title": title, "Tags": "moneybag", "Click": r["link"]})
        try:
            urllib.request.urlopen(req, timeout=15).read()
        except Exception as e:
            print(f"  alert failed: {e}")
        seen[alert_key(r)] = now
    for r in new[5:]:
        seen[alert_key(r)] = now
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(seen, f)
    print(f"  Sent {min(len(new), 5)} new alert(s) to your phone.")


def save(rows):
    os.makedirs(OUT, exist_ok=True)
    path = os.path.join(OUT, f"arbs_{datetime.now().strftime('%Y%m%d_%H%M')}.csv")
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=MAX_DAYS, help="max days until the market settles")
    ap.add_argument("--notify", action="store_true", help="send new finds to your phone (needs NTFY_TOPIC)")
    a = ap.parse_args()

    t0 = time.time()
    print(f"Scanning markets that settle within {a.days:g} days...")
    km = fetch_kalshi(a.days)
    print(f"  Kalshi: {len(km)} markets")
    pm = fetch_poly(a.days)
    print(f"  Polymarket: {len(pm)} markets")

    rows = scan_bundles(km, a.days) + scan_games(km, pm) + scan_other(km, pm)
    rows.sort(key=lambda r: (r["verdict"].startswith("SUSPICIOUS"), -r["profit_pct"]))

    print(f"\n=== {len(rows)} possible arb(s) at {MIN_PROFIT_PCT}%+ after fees ===")
    for r in rows[:20]:
        print(f"  [{r['platforms']}] {r['profit_pct']}% | {r['market']}\n      {r['strategy']} | cost {r['cost_after_fees']}"
              f" -> {r['payout']} | {r['days_to_settle']}d | size {r['size_available']} | {r['verdict']}")
    if rows:
        print(f"\n  Saved -> {save(rows)}")
        if a.notify:
            notify(rows)
    else:
        print("  None right now. That's normal; arbs are rare and short-lived.")
    print(f"\nDone in {time.time() - t0:.0f}s. Always re-check live prices and both sites' rules before trading.")


if __name__ == "__main__":
    main()
