"""
Prediction-market arbitrage scanner (read-only; it never places trades).

Looks only at markets that settle soon: 2%+ arbs settling within 8 days,
and 5%+ arbs settling within 30 days.

1. BUNDLE arbs on Kalshi (also what Robinhood shows for Kalshi-routed contracts):
   In a "pick one winner" event, exactly one outcome pays $1. If the YES asks of all
   outcomes add up to less than $1 after fees, buying one of each locks in a profit.

2. GAME arbs across platforms (NBA, NFL, NHL, MLB, WNBA, college):
   Kalshi/Robinhood, Polymarket, Crypto.com, and (with --novig) Novig + ProphetX.
   Games are matched by league + date + team codes/names.
   "Team A wins" on one platform + "Team B wins" on another < $1  ->  one of them pays $1.

3. OTHER yes/no markets, Kalshi vs Polymarket, matched by title (less reliable:
   ALWAYS compare the rules on both sites).

Run:   python scanner.py                  full scan (about 8 min)
       python scanner.py --games-only     games only (about 1 min)
       python scanner.py --novig          also check Novig + ProphetX (uses Odds API credits)
       python scanner.py --notify         send new finds to your phone via ntfy
Env vars: NTFY_TOPIC (phone alerts), ODDS_API_KEY (for --novig).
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
MAX_DAYS = 8                  # markets settling within this many days...
MIN_PROFIT_PCT = 2.0          # ...are reported at this % profit or more (after fees)
LONG_MAX_DAYS = 30            # markets settling within this many days...
LONG_MIN_PROFIT_PCT = 5.0     # ...are reported only at this higher % (your money is tied up longer)
LIVE_LOOKBACK_HOURS = 6       # treat games that started this many hours ago as possibly live
LIVE_RESCAN_SECONDS = 30      # while games are live, rescan this often (--live-minutes)
CONFIRM_SECONDS = 30          # a gap must still be there this long later before you're alerted
STAKE_BUDGET = 10.0           # alerts say how to split this many dollars across the legs
SUSPICIOUS_PCT = 15.0         # real arbs are small; above this is almost always a mismatch / stale price
KALSHI_FEE_COEF = 0.07        # Kalshi taker fee = ceil(0.07 * contracts * P * (1-P)) to the cent
EXTRA_FEE_PER_CONTRACT = 0.01 # Robinhood charges about $0.01/contract; set 0 if trading on Kalshi directly
POLY_FEE_PCT = 1.0            # cushion for Polymarket fees/slippage (% of cost); verify for Polymarket US
CRYPTO_FEE_PER_CONTRACT = 0.02  # Crypto.com fee estimate per $1 contract; verify in the app
NOVIG_FEE_PCT = 1.0           # cushion for Novig (% of cost); Novig advertises no commission
PROPHETX_FEE_PCT = 2.0        # cushion for ProphetX commission (% of cost); verify in the app
MIN_BID_SUM = 0.85            # bundle check: YES bids must sum to at least this (outcome list complete)
MATCH_THRESHOLD = 0.62        # title matching strictness for non-game markets (0-1)
USE_POLY_INTL = False         # international Polymarket isn't open to US users, so it's off; Polymarket US is used
PMUS_NAME = "Polymarket US"
PMUS_LEAGUE = {"wcbb": "cwbb"}  # Polymarket US league code -> this scanner's league code
USE_CRYPTO_GAMES = False      # Crypto.com's feed shows sports prices, but they aren't tradeable for you (politics only)
ODDS_API_SPORTS = ["basketball_nba", "americanfootball_nfl", "icehockey_nhl", "basketball_ncaab"]
# --------------------------------------------------------------------------

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
GAMMA = "https://gamma-api.polymarket.com"     # Polymarket INTERNATIONAL (not available to US users)
PMUS = "https://gateway.polymarket.us"          # Polymarket US public market data (no key needed)
CRYPTO = "https://data-api.crypto.com/api/v1/predictions"
ODDS = "https://api.the-odds-api.com/v4"
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "results")
STATE = os.path.join(HERE, "state", "seen.json")

# one name per league, and what each platform calls it
KALSHI_SERIES = {"nba": "KXNBAGAME", "nfl": "KXNFLGAME", "nhl": "KXNHLGAME", "mlb": "KXMLBGAME",
                 "cbb": "KXNCAAMBGAME", "cwbb": "KXNCAAWBGAME", "cfb": "KXNCAAFGAME", "wnba": "KXWNBAGAME"}
SERIES_LEAGUE = {v: k for k, v in KALSHI_SERIES.items()}
CRYPTO_KINDS = {"NBA": "nba", "NFL": "nfl", "NHL": "nhl", "MLB": "mlb", "CBB": "cbb", "CFB": "cfb", "WNBA": "wnba"}
ODDS_LEAGUE = {"basketball_nba": "nba", "americanfootball_nfl": "nfl", "icehockey_nhl": "nhl",
               "baseball_mlb": "mlb", "basketball_ncaab": "cbb", "americanfootball_ncaaf": "cfb",
               "basketball_wnba": "wnba"}
TIE_RISK = {"nfl", "cfb"}     # a tie/void could break the hedge; read both rule pages
ABBR_ALIAS = {"WSH": "WAS", "GS": "GSW", "NY": "NYK", "SA": "SAS", "NO": "NOP", "PHO": "PHX",
              "UTAH": "UTA", "TB": "TBL", "NJ": "NJD", "LV": "VGK", "SJ": "SJS", "KC": "KAN"}
KALSHI_NAME = "Kalshi/Robinhood"   # Kalshi contracts can be bought on Kalshi or in Robinhood

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


# ---------------------------------------------------------------- helpers
def get_json(url, params=None, retries=4, want_headers=False):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "arb-scanner/3.0", "Accept": "application/json"})
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.loads(r.read().decode("utf-8"))
                return (data, dict(r.headers)) if want_headers else data
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 404, 422) or attempt == retries - 1:
                raise
            time.sleep(2 * (attempt + 1))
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


def parse_time(iso):
    try:
        t = datetime.fromisoformat(str(iso).replace("Z", "+00:00").replace(" ", "T"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def days_until(iso):
    t = parse_time(iso)
    if not t:
        return None
    return max((t - datetime.now(timezone.utc)).total_seconds() / 86400, 0.01)


def us_date(iso):
    """Calendar date of a UTC timestamp in US Eastern time (approximate, UTC-5)."""
    t = parse_time(iso)
    return (t - timedelta(hours=5)).date() if t else None


def norm(s):
    words = re.findall(r"[a-z0-9]+", (s or "").lower().replace("&", " and "))
    # "St." means Saint at the start ("St. John's") and State elsewhere ("Colorado St.")
    words = [("saint" if i == 0 else "state") if w == "st" else w for i, w in enumerate(words)]
    out = " ".join(words)
    return NAME_ALIAS.get(out, out)


# short school names used by Polymarket US -> the names Kalshi uses (after norm)
NAME_ALIAS = {"uml": "umass lowell", "uncw": "unc wilmington", "eiu": "eastern illinois", "usi": "southern indiana",
              "mtsu": "middle tennessee", "sela": "southeastern louisiana", "ga tech": "georgia tech",
              "nm state": "new mexico state", "ut martin": "tennessee martin", "nicholls": "nicholls state",
              "uncg": "unc greensboro", "unca": "unc asheville", "siue": "siu edwardsville", "fiu": "florida international",
              "fau": "florida atlantic", "utep": "ut el paso", "utsa": "ut san antonio", "ucf": "central florida",
              "smu": "southern methodist", "lmu": "loyola marymount", "vcu": "virginia commonwealth",
              "uab": "alabama birmingham", "umbc": "maryland baltimore county", "njit": "new jersey tech",
              "fgcu": "florida gulf coast", "etsu": "east tennessee state", "wku": "western kentucky",
              "nku": "northern kentucky", "liu": "long island", "ole miss": "mississippi", "pitt": "pittsburgh",
              "uconn": "connecticut", "umass": "massachusetts", "csun": "cal state northridge",
              "csuf": "cal state fullerton", "csub": "cal state bakersfield", "ucsb": "uc santa barbara"}


def stake_plan(legs, leg_costs, budget=None):
    """How to split `budget` dollars across the legs so every outcome pays the same.
    leg_costs = fee-inclusive cost of ONE contract on each leg (same order as legs)."""
    budget = budget or STAKE_BUDGET
    if not leg_costs or len(leg_costs) != len(legs) or sum(leg_costs) <= 0:
        return ""
    sets = budget / sum(leg_costs)            # contracts to buy on EACH leg
    lines = []
    for (plat, what), c in zip(legs, leg_costs):
        price = re.search(r"@([0-9.]+)", what)
        n = f" (~{sets:.0f} contracts @{float(price.group(1)):.2f})" if price else ""
        lines.append(f"${sets * c:.2f} on {plat}: {re.sub(r' @[0-9.]+', '', what)}{n}")
    lines.append(f"Either way you get back ${sets:.2f} (profit ${sets - budget:.2f})")
    return "\n".join(lines)


def row(kind, name, legs, cost, payout, days, size, link, extra="", leg_costs=None, links=None):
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
        "stakes": stake_plan(legs, leg_costs) if payout == 1.0 else "",
        "buttons": links or [(legs[0][0], link)],
    }


# ---------------------------------------------------------------- fetch: Kalshi
def fetch_kalshi_games(max_days):
    """Kalshi game markets stay open ~1-2 weeks after the game, so filter by the GAME date in the ticker."""
    out = fetch_kalshi(None, list(KALSHI_SERIES.values()))
    today = datetime.now(timezone.utc).date()
    keep = []
    for m in out:
        mm = re.match(r"[A-Z0-9]+-(\d{2}[A-Z]{3}\d{2})", m["event_ticker"])
        try:
            d = datetime.strptime(mm.group(1).title(), "%y%b%d").date()
        except (AttributeError, ValueError):
            continue
        if today - timedelta(days=1) <= d <= today + timedelta(days=max_days):
            keep.append(m)
    return keep


def fetch_kalshi(max_days, series=None):
    max_ts = int(time.time() + max_days * 86400) if max_days else None
    out = []
    for s in (series or [None]):
        cursor = None
        while True:
            p = {"status": "open", "limit": 1000, "mve_filter": "exclude"}
            if max_ts:
                p["max_close_ts"] = max_ts
            if s:
                p["series_ticker"] = s
            if cursor:
                p["cursor"] = cursor
            d = get_json(f"{KALSHI}/markets", p)
            out.extend(d.get("markets", []))
            cursor = d.get("cursor")
            if not cursor or not d.get("markets"):
                break
            time.sleep(0.1)
    return out


# ---------------------------------------------------------------- fetch: Polymarket
def fetch_poly(max_days, games_only=False):
    now = datetime.now(timezone.utc)
    end = (now + timedelta(days=max_days + 1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    start = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    out, cursor = [], None
    for _ in range(2000):  # up to 200,000 markets
        p = {"closed": "false", "limit": 100, "end_date_min": start, "end_date_max": end}
        if games_only:
            p["sports_market_types"] = "moneyline"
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


def fetch_poly_live(hours=LIVE_LOOKBACK_HOURS):
    """Polymarket sets a game's endDate to its START time, so games in progress fall outside the normal
    window. Fetch moneyline markets that started in the last few hours (live games)."""
    now = datetime.now(timezone.utc)
    p = {"closed": "false", "limit": 100, "sports_market_types": "moneyline",
         "end_date_min": (now - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ"),
         "end_date_max": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
    out, cursor = [], None
    for _ in range(50):
        if cursor:
            p["after_cursor"] = cursor
        d = get_json(f"{GAMMA}/markets/keyset", p)
        ms = d.get("markets") or []
        out.extend(ms)
        cursor = d.get("next_cursor")
        if not cursor or not ms:
            break
    return [m for m in out if m.get("enableOrderBook") and m.get("active", True)]


def poly_is_live(m):
    """Started, and not yet decided (price not pinned near 0 or 1)."""
    start = parse_time(m.get("gameStartTime") or m.get("endDate"))
    bid = num(m.get("bestBid"))
    return bool(start and start <= datetime.now(timezone.utc) and 0.03 < bid < 0.97)


# ---------------------------------------------------------------- fetch: Polymarket US
def fetch_pmus_games(max_days):
    """All open Polymarket US game-winner markets that started within LIVE_LOOKBACK_HOURS or start within max_days."""
    now = datetime.now(timezone.utc)
    lo, hi = now - timedelta(hours=LIVE_LOOKBACK_HOURS), now + timedelta(days=max_days + 1)
    out, off = [], 0
    while off < 20000:
        d = get_json(f"{PMUS}/v1/markets", {"limit": 100, "offset": off, "active": "true", "closed": "false",
                                            "marketTypes": "moneyline"})
        ms = d.get("markets") or []
        out.extend(ms)
        off += 100
        if len(ms) < 100:
            break
    keep = []
    for m in out:
        t = parse_time(m.get("gameStartTime"))
        if t and lo <= t <= hi and m.get("status") == "MARKET_STATUS_OPEN":
            keep.append(m)
    return keep


def pmus_cost(p, coef):
    """Polymarket US taker fee = coefficient x p x (1-p) per contract (coefficient comes with each market)."""
    return p + coef * p * (1 - p)


def pmus_games(ms):
    games = []
    now = datetime.now(timezone.utc)
    for m in ms:
        mm = re.match(r"[a-z]+-([a-z0-9]+)-([a-z0-9]+)-([a-z0-9]+)-(\d{4}-\d{2}-\d{2})$", m.get("slug", ""))
        if not mm:
            continue
        lg = PMUS_LEAGUE.get(mm.group(1), mm.group(1))
        if lg not in KALSHI_SERIES:
            continue
        outs = json.loads(m.get("outcomes") or "[]")
        sides = m.get("marketSides") or []
        if len(outs) != 2 or len(sides) != 2:
            continue
        bid = num((m.get("bestBidQuote") or {}).get("value"))
        ask = num((m.get("bestAskQuote") or {}).get("value"))
        coef = num(m.get("feeCoefficient")) or 0.11
        long_side = next((x for x in sides if x.get("long")), sides[0])
        short_side = next((x for x in sides if x is not long_side), sides[1])
        teams = []
        for side, price, code in ((long_side, ask, mm.group(2)), (short_side, 1 - bid if ok_price(bid) else 0, mm.group(3))):
            if not ok_price(price):
                break
            t = side.get("team") or {}
            label = side.get("description") or t.get("name") or code
            if lg == "cwbb":   # women's teams are named "Kent State W" etc.
                t = {k: re.sub(r"\s*(\(W\)|W)$", "", v.strip()) if isinstance(v, str) else v for k, v in t.items()}
            teams.append(team(t.get("abbreviation") or code,
                              [label, t.get("name"), t.get("safeName"), t.get("alias")],
                              pmus_cost(price, coef), f"'{label} to win' @{price:.3f}"))
        if len(teams) != 2:
            continue
        start = parse_time(m.get("gameStartTime"))
        games.append({"platform": PMUS_NAME, "league": lg,
                      "date": datetime.strptime(mm.group(4), "%Y-%m-%d").date(),
                      "title": m.get("question", ""), "days": days_until(m.get("gameStartTime")),
                      "link": f"https://polymarket.us/sports/{mm.group(1)}/{m['slug'].split('-', 1)[1]}",
                      "teams": teams,
                      "live": bool(start and start <= now and 0.03 < bid < 0.97)})
    return games


def poly_prices(m):
    """(ask for outcome 0, ask for outcome 1). Buying outcome 1 = selling outcome 0 at its bid."""
    ask0, bid0 = num(m.get("bestAsk")), num(m.get("bestBid"))
    a0 = ask0 if ok_price(ask0) else None
    a1 = 1 - bid0 if ok_price(bid0) else None
    return a0, a1


def kalshi_link(event_ticker):
    """Opens the exact event in the Kalshi app/site (the middle part of the path can be anything)."""
    return f"https://kalshi.com/markets/{event_ticker.split('-')[0].lower()}/m/{event_ticker.lower()}"


def poly_link(m):
    ev = (m.get("events") or [{}])[0]
    return f"https://polymarket.com/event/{ev.get('slug') or m.get('slug', '')}"


# ---------------------------------------------------------------- fetch: Crypto.com
def fetch_crypto(max_days):
    games = []
    limit_date = datetime.now(timezone.utc) + timedelta(days=max_days)
    for kind, league in CRYPTO_KINDS.items():
        cursor = None
        for _ in range(40):
            p = {"kind": kind, "limit": 100}
            if cursor:
                p["cursor"] = cursor
            try:
                d = get_json(f"{CRYPTO}/events", p)
            except Exception as e:
                print(f"  Crypto.com {kind}: {e}")
                break
            for e in d.get("data", []):
                if e.get("type") != "match" or e.get("status") != "active":
                    continue
                t = parse_time(e.get("event_date"))
                if not t or t > limit_date or t < datetime.now(timezone.utc) - timedelta(hours=6):
                    continue
                g = crypto_game(e, league)
                if g:
                    games.append(g)
            pg = d.get("pagination") or {}
            cursor = pg.get("next_cursor")
            if not pg.get("has_more") or not cursor:
                break
            time.sleep(0.1)
    return games


# ---------------------------------------------------------------- games: one shape for every platform
# A game = {"platform", "league", "date", "title", "link", "days", "teams": [team, team]}
# A team = {"abbr", "names": set, "cost": $ to win $1 if this team wins (after fees), "buy": text, "size"}

def team(abbr, names, cost, buy, size=None):
    abbr = (abbr or "").upper()
    return {"abbr": ABBR_ALIAS.get(abbr, abbr), "names": {norm(n) for n in names if n}, "cost": cost,
            "buy": buy, "size": size}


def kalshi_games(kmarkets):
    by_event = {}
    for m in kmarkets:
        series, _, rest = m["event_ticker"].partition("-")
        if series in SERIES_LEAGUE:
            by_event.setdefault(m["event_ticker"], []).append(m)
    games = []
    for et, ms in by_event.items():
        if len(ms) != 2:
            continue
        series, _, rest = et.partition("-")
        mm = re.match(r"(\d{2}[A-Z]{3}\d{2})", rest)
        if not mm:
            continue
        try:
            date = datetime.strptime(mm.group(1).title(), "%y%b%d").date()
        except ValueError:
            continue
        teams = []
        for i, m in enumerate(ms):
            other = ms[1 - i]
            code = m["ticker"].rsplit("-", 1)[-1]
            name = m.get("yes_sub_title") or ""
            opts = []
            y, n = num(m.get("yes_ask_dollars")), num(other.get("no_ask_dollars"))
            if ok_price(y):
                opts.append((kalshi_cost(y), f"YES '{name} wins' @{y:.2f}", num(m.get("yes_ask_size_fp"))))
            if ok_price(n):
                oname = other.get("yes_sub_title") or ""
                opts.append((kalshi_cost(n), f"NO on '{oname} wins' @{n:.2f}", num(other.get("no_ask_size_fp"))))
            if not opts:
                teams = []
                break
            cost, buy, size = min(opts)
            teams.append(team(code, [name], cost, buy, round(size) if size else None))
        if len(teams) == 2:
            game_day = datetime(date.year, date.month, date.day, 23, tzinfo=timezone.utc)
            games.append({"platform": KALSHI_NAME, "league": SERIES_LEAGUE[series], "date": date,
                          "title": " vs. ".join(m.get("yes_sub_title") or "?" for m in ms),
                          "days": days_until(game_day.isoformat()),
                          "link": f"https://kalshi.com/markets/{series.lower()}/game/{et.lower()}", "teams": teams})
    return games


def poly_games(poly):
    games = []
    for p in poly:
        mm = re.match(r"([a-z]+)-([a-z0-9]+)-([a-z0-9]+)-(\d{4}-\d{2}-\d{2})$", p.get("slug", ""))
        if not mm or mm.group(1) not in KALSHI_SERIES:
            continue
        outs = json.loads(p.get("outcomes") or "[]")
        if len(outs) != 2:
            continue
        a0, a1 = poly_prices(p)
        if not (a0 and a1):
            continue
        teams = [team(mm.group(2), [outs[0]], poly_cost(a0), f"'{outs[0]} to win' @{a0:.3f}"),
                 team(mm.group(3), [outs[1]], poly_cost(a1), f"'{outs[1]} to win' @{a1:.3f}")]
        games.append({"platform": "Polymarket", "league": mm.group(1),
                      "date": datetime.strptime(mm.group(4), "%Y-%m-%d").date(),
                      "title": p.get("question", ""), "days": days_until(p.get("endDate")),
                      "link": poly_link(p), "teams": teams, "live": poly_is_live(p)})
    return games


def crypto_game(e, league):
    ml = [c for c in e.get("contracts", []) if c.get("status") == "active"
          and (c.get("market_type") or {}).get("name") == "moneyline"
          and (c.get("market_type") or {}).get("period") == "full"]
    if len(ml) != 2:
        return None
    teams = []
    for i, c in enumerate(ml):
        other = ml[1 - i]
        t = c.get("team") or {}
        opts = []
        y, n = num(c.get("yes")), num(other.get("no"))
        if ok_price(y):
            opts.append((y + CRYPTO_FEE_PER_CONTRACT, f"YES '{c.get('title')}' @{y:.2f}"))
        if ok_price(n):
            opts.append((n + CRYPTO_FEE_PER_CONTRACT, f"NO on '{other.get('title')}' @{n:.2f}"))
        if not opts:
            return None
        cost, buy = min(opts)
        names = [c.get("title"), t.get("name"), f"{t.get('city', '')} {t.get('name', '')}".strip()]
        teams.append(team(t.get("abbrev"), names, cost, buy))
    return {"platform": "Crypto.com", "league": league, "date": us_date(e.get("event_date")),
            "title": e.get("title", ""), "days": days_until(e.get("event_date")),
            "link": "https://crypto.com/prediction", "teams": teams}


def fetch_odds_api(max_days):
    """Novig + ProphetX game prices through The Odds API (costs 1 credit per sport)."""
    key = os.environ.get("ODDS_API_KEY", "").strip()
    if not key:
        print("  ODDS_API_KEY not set - skipping Novig/ProphetX")
        return []
    games, limit = [], datetime.now(timezone.utc) + timedelta(days=max_days)
    for sport in ODDS_API_SPORTS:
        try:
            data, hdr = get_json(f"{ODDS}/sports/{sport}/odds", {
                "apiKey": key, "bookmakers": "novig,prophetx", "markets": "h2h", "oddsFormat": "decimal"},
                retries=2, want_headers=True)
        except Exception as e:
            print(f"  Odds API {sport}: {e}")
            continue
        left = {k.lower(): v for k, v in hdr.items()}.get("x-requests-remaining", "?")
        print(f"  Odds API {sport}: {len(data)} games (credits left this month: {left})")
        for ev in data:
            t = parse_time(ev.get("commence_time"))
            if not t or t > limit:
                continue
            for bk in ev.get("bookmakers", []):
                plat = {"novig": "Novig", "prophetx": "ProphetX"}.get(bk.get("key"))
                fee = NOVIG_FEE_PCT if plat == "Novig" else PROPHETX_FEE_PCT
                h2h = next((m for m in bk.get("markets", []) if m.get("key") == "h2h"), None)
                if not plat or not h2h or len(h2h.get("outcomes", [])) != 2:
                    continue
                teams = []
                for o in h2h["outcomes"]:
                    dec = num(o.get("price"))
                    if dec <= 1:
                        break
                    price = 1 / dec
                    teams.append(team("", [o.get("name")], price * (1 + fee / 100),
                                      f"'{o.get('name')}' @{dec:.2f} odds (={price:.3f})"))
                if len(teams) == 2:
                    games.append({"platform": plat, "league": ODDS_LEAGUE[sport], "date": us_date(ev["commence_time"]),
                                  "title": f"{ev.get('away_team')} @ {ev.get('home_team')}",
                                  "days": days_until(ev.get("commence_time")),
                                  "link": "https://novig.us" if plat == "Novig" else "https://www.prophetx.co",
                                  "teams": teams})
    return games


DIFFERENT_SCHOOL = set("state st a and m tech southern northern eastern western central north south east west "
                       "oh fl international christian poly university college ul".split())


def same_team(a, b):
    if a["abbr"] and b["abbr"] and a["abbr"] == b["abbr"]:
        return True
    for x in a["names"]:
        for y in b["names"]:
            if not x or not y:
                continue
            if x == y:
                return True
            wx, wy = set(x.split()), set(y.split())
            # "Kansas" must not match "Kansas State", "Miami" must not match "Miami (OH)" etc.
            if (wx ^ wy) & DIFFERENT_SCHOOL:
                continue
            if (wx <= wy or wy <= wx) and min(len(x), len(y)) >= 4:
                return True
            if min(len(x), len(y)) >= 5 and (x.startswith(y) or y.startswith(x)):
                return True
    return False


def pair_teams(g1, g2):
    """Return [(team in g1, same team in g2), ...] or None if the games don't match."""
    a, b = g1["teams"], g2["teams"]
    if same_team(a[0], b[0]) and same_team(a[1], b[1]) and not same_team(a[0], b[1]):
        return [(a[0], b[0]), (a[1], b[1])]
    if same_team(a[0], b[1]) and same_team(a[1], b[0]) and not same_team(a[0], b[0]):
        return [(a[0], b[1]), (a[1], b[0])]
    return None


def scan_games(games):
    found = []
    for i, g1 in enumerate(games):
        for g2 in games[i + 1:]:
            if g1["platform"] == g2["platform"] or g1["league"] != g2["league"]:
                continue
            if not g1["date"] or not g2["date"] or abs((g1["date"] - g2["date"]).days) > 1:
                continue
            pairs = pair_teams(g1, g2)
            if not pairs:
                continue
            (x1, x2), (y1, y2) = pairs      # x = team X on each platform, y = team Y
            name = f"{g1['title']}  [{g1['league'].upper()}]"
            note = "tie/void rules matter" if g1["league"] in TIE_RISK else ""
            if g1.get("live") or g2.get("live"):
                note = "LIVE game - prices move fast, act quickly" + (f"; {note}" if note else "")
            days = g1["days"] or g2["days"]
            for (ta, ga), (tb, gb) in (((x1, g1), (y2, g2)), ((y1, g1), (x2, g2))):
                cost = ta["cost"] + tb["cost"]
                if (1 - cost) / cost * 100 < MIN_PROFIT_PCT:
                    continue
                size = min(s for s in (ta["size"], tb["size"]) if s) if (ta["size"] or tb["size"]) else None
                legs = [(ga["platform"], ta["buy"]), (gb["platform"], tb["buy"])]
                link = next((g["link"] for g in (ga, gb) if g["platform"] != KALSHI_NAME), ga["link"])
                found.append(row("game", name, legs, cost, 1.0, days, size, link, note,
                                 leg_costs=[ta["cost"], tb["cost"]],
                                 links=[(ga["platform"], ga["link"]), (gb["platform"], gb["link"])]))
    return found


# ---------------------------------------------------------------- bundles (Kalshi)
def scan_bundles(kmarkets):
    by_event = {}
    for m in kmarkets:
        by_event.setdefault(m["event_ticker"], []).append(m)
    found = []
    for et, ms in by_event.items():
        if len(ms) < 2 or et.split("-")[0] in SERIES_LEAGUE:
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
            try:  # only now ask Kalshi whether the outcomes really are "exactly one wins"
                ev = get_json(f"{KALSHI}/events/{et}").get("event", {})
                if not ev.get("mutually_exclusive"):
                    continue
                allm = get_json(f"{KALSHI}/markets", {"event_ticker": et, "status": "open", "limit": 1000})["markets"]
                if len(allm) != len(ms):   # some outcomes close outside our window
                    continue
            except Exception:
                continue
            days = max((days_until(m.get("close_time")) or 0) for m in ms)
            found.append(row("bundle", ev.get("title", et), [(KALSHI_NAME, f"{strat} ({len(ms)} outcomes)")],
                             cost, payout, days, round(size) if size else None,
                             kalshi_link(et)))
    return found


# ---------------------------------------------------------------- other yes/no (Kalshi vs Polymarket)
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
            continue  # games handled separately
        ya, na = poly_prices(p)
        if ya and na:
            pm.append((p, tokens(p.get("question", "")), ya, na))
    found = []
    for m in kmarkets:
        if m["event_ticker"].split("-")[0] in SERIES_LEAGUE:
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
                                 None, poly_link(p), f"title match {best_s:.2f} - compare rules",
                                 leg_costs=[kalshi_cost(kp), poly_cost(pp)],
                                 links=[(KALSHI_NAME, kalshi_link(m["event_ticker"])), ("Polymarket", poly_link(p))]))
    return found


# ---------------------------------------------------------------- alerts / output
def alert_text(r):
    """(title, body) for a phone notification."""
    if r.get("alert"):            # undervalued-favorite alerts bring their own text
        return r["alert"]
    live = "LIVE " if "LIVE game" in r["verdict"] else ""
    title = f"{live}{r['profit_pct']}% arb on {r['platforms']}"
    if r.get("stakes"):
        plan = f"With ${STAKE_BUDGET:g}:\n{r['stakes']}\n"
    else:
        plan = "".join(f"- {leg}\n" for leg in r["strategy"].split("  +  "))
    body = (f"{r['market']}\n" + plan +
            f"Cost ${r['cost_after_fees']} -> pays ${r['payout']} | settles in {r['days_to_settle']}d | "
            f"size {r['size_available']}\n{r['verdict']}")
    return title, body


PREV_KEYS = None   # arbs seen in the previous scan of this run (for the two-scan check)


def button_label(platform):
    return "Open " + platform.split("/")[0]


def notify(rows):
    """Send new arbs to your phone. Game arbs are only sent once they show up in two scans in a row
    (CONFIRM_SECONDS apart), which filters out most one-site-lagging blips.
    Returns how many new game arbs are waiting for that second look."""
    global PREV_KEYS
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        print("  (NTFY_TOPIC not set - skipping phone alerts)")
        return 0
    try:
        with open(STATE, encoding="utf-8") as f:
            seen = json.load(f)
    except Exception:
        seen = {}
    now = time.time()
    seen = {k: t for k, t in seen.items() if now - t < 6 * 3600}   # re-alert after 6 hours
    new = [r for r in rows if r["key"] not in seen and not r["verdict"].startswith("SUSPICIOUS")]
    prev, PREV_KEYS = PREV_KEYS, {r["key"] for r in rows}
    ready = [r for r in new if r["type"] not in ("game", "fav-live") or (prev is not None and r["key"] in prev)]
    waiting = len(new) - len(ready)
    for r in ready[:5]:
        title, body = alert_text(r)
        buttons = "; ".join(f"view, {button_label(p)}, {u}" for p, u in r["buttons"][:3])
        req = urllib.request.Request(f"https://ntfy.sh/{topic}", data=body.encode("utf-8"), method="POST",
                                     headers={"Title": title, "Tags": "moneybag", "Click": r["buttons"][0][1],
                                              "Actions": buttons})
        try:
            urllib.request.urlopen(req, timeout=15).read()
        except Exception as e:
            print(f"  alert failed: {e}")
    for r in ready:
        seen[r["key"]] = now
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(seen, f)
    print(f"  Sent {min(len(ready), 5)} new alert(s) to your phone."
          + (f" {waiting} more waiting for a second look." if waiting else ""))
    return waiting


def save(rows):
    os.makedirs(OUT, exist_ok=True)
    path = os.path.join(OUT, f"arbs_{datetime.now().strftime('%Y%m%d_%H%M')}.csv")
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return path


def dedupe(markets):
    seen, out = set(), []
    for m in markets:
        if m.get("id") not in seen:
            seen.add(m.get("id"))
            out.append(m)
    return out


def show(rows):
    for r in rows[:20]:
        print(f"  [{r['platforms']}] {r['profit_pct']}% | {r['market']}\n      {r['strategy']} | cost {r['cost_after_fees']}"
              f" -> {r['payout']} | {r['days_to_settle']}d | size {r['size_available']} | {r['verdict']}")


def find_favorites(market_games, days, live_only=False):
    import favorites
    try:
        fav = favorites.find(market_games, days, live_only=live_only)
    except Exception as e:
        print(f"  favorites check failed: {e}")
        return []
    print(f"  Undervalued favorites: {len(fav)}")
    favorites.show(fav)
    return fav[:favorites.MAX_ALERTS]


def live_loop(minutes, notify_on, t0, fav_on=False):
    """Rescan today's games every LIVE_RESCAN_SECONDS while any game is in progress."""
    deadline = t0 + minutes * 60
    n = 0
    while time.time() + LIVE_RESCAN_SECONDS + 20 < deadline:
        time.sleep(LIVE_RESCAN_SECONDS)
        try:
            pg = pmus_games(fetch_pmus_games(1))
            live = sum(g["live"] for g in pg)
            if not live:
                print("  No games in progress - stopping live mode.")
                return
            kg = kalshi_games(fetch_kalshi_games(1))
            rows = scan_games(kg + pg)
        except Exception as e:
            print(f"  live scan error: {e}")
            continue
        n += 1
        rows.sort(key=lambda r: (r["verdict"].startswith("SUSPICIOUS"), -r["profit_pct"]))
        print(f"  live scan {n} ({datetime.now(timezone.utc):%H:%M:%S} UTC, {live} live games): {len(rows)} arb(s)")
        show(rows)
        if fav_on:
            rows = rows + find_favorites(kg + pg, 1, live_only=True)
        if notify_on:
            notify(rows)   # also when empty, so a gap must appear in two scans IN A ROW
    print(f"  Live mode finished after {n} rescans.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=MAX_DAYS, help="max days until the market settles")
    ap.add_argument("--games-only", action="store_true", help="only scan games (fast)")
    ap.add_argument("--novig", action="store_true", help="also check Novig + ProphetX (uses Odds API credits)")
    ap.add_argument("--notify", action="store_true", help="send new finds to your phone (needs NTFY_TOPIC)")
    ap.add_argument("--live-minutes", type=float, default=0,
                    help=f"afterwards, keep rescanning every {LIVE_RESCAN_SECONDS}s for up to this many minutes "
                         "while games are in progress")
    ap.add_argument("--favorites", action="store_true",
                    help="also look for undervalued heavy favorites (see favorites.py)")
    a = ap.parse_args()

    t0 = time.time()
    window = max(a.days, LONG_MAX_DAYS)   # load the longer window too; short/long rules are applied below
    print(f"Scanning {'games' if a.games_only else 'markets'}: {MIN_PROFIT_PCT}%+ if they settle within "
          f"{a.days:g} days, {LONG_MIN_PROFIT_PCT}%+ if within {window:g} days (live games included)...")
    kgm = fetch_kalshi_games(window)
    km = [] if a.games_only else [m for m in fetch_kalshi(window) if m["event_ticker"].split("-")[0] not in SERIES_LEAGUE]
    print(f"  Kalshi: {len(kgm)} game markets" + ("" if a.games_only else f" + {len(km)} other markets"))
    pm = []
    if USE_POLY_INTL and not a.games_only:
        pm = dedupe(fetch_poly_live() + fetch_poly(window))
        print(f"  Polymarket (international): {len(pm)} markets")
    usm = fetch_pmus_games(window)
    print(f"  Polymarket US: {len(usm)} game markets")
    cg = fetch_crypto(window) if USE_CRYPTO_GAMES else []
    if USE_CRYPTO_GAMES:
        print(f"  Crypto.com: {len(cg)} games")
    og = fetch_odds_api(window) if a.novig else []
    if a.novig:
        print(f"  Novig/ProphetX: {len(og)} game prices")

    pg = pmus_games(usm)
    print(f"  Games in progress right now: {sum(g['live'] for g in pg)}")
    games = kalshi_games(kgm) + pg + cg + og
    rows = scan_games(games)
    if not a.games_only:
        rows += scan_bundles(km) + (scan_other(km, pm) if pm else [])
    # longer markets tie up your money, so they must clear a higher bar
    rows = [r for r in rows if r["days_to_settle"] == "" or r["days_to_settle"] <= a.days
            or r["profit_pct"] >= LONG_MIN_PROFIT_PCT]
    rows.sort(key=lambda r: (r["verdict"].startswith("SUSPICIOUS"), -r["profit_pct"]))

    print(f"\n=== {len(rows)} possible arb(s) after fees ===")
    show(rows)
    if rows:
        print(f"\n  Saved -> {save(rows)}")
    else:
        print("  None right now. That's normal; arbs are rare and short-lived.")
    fav = find_favorites(kalshi_games(kgm) + pg, a.days) if a.favorites else []
    if a.notify and notify(rows + fav):
        # new game arbs only get sent if they're still there a moment later
        print(f"\nSecond look in {CONFIRM_SECONDS}s...")
        time.sleep(CONFIRM_SECONDS)
        try:
            pg = pmus_games(fetch_pmus_games(window))
            again = scan_games(kalshi_games(fetch_kalshi_games(window)) + pg + cg + og)
            again = [r for r in again if r["days_to_settle"] <= a.days or r["profit_pct"] >= LONG_MIN_PROFIT_PCT]
            show(again)
            notify(again)
        except Exception as e:
            print(f"  second look failed: {e}")
    if a.live_minutes and not any(g["live"] for g in pg):
        print("\nNo games in progress - skipping live mode.")
    elif a.live_minutes:
        print(f"\nLive mode: rescanning every {LIVE_RESCAN_SECONDS}s while games are in progress...")
        live_loop(a.live_minutes, a.notify, t0, fav_on=a.favorites)
    print(f"\nDone in {time.time() - t0:.0f}s. Always re-check live prices and both sites' rules before trading.")


if __name__ == "__main__":
    main()
