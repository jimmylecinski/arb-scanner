"""Undervalued heavy favorites.

Finds games where one team has at least an 85% fair chance to win, and the price to buy that team on
Kalshi/Robinhood or Polymarket US (after fees) is clearly BELOW that fair chance.

This is NOT arbitrage: if the favorite loses, you lose your whole stake. It only pays off over many
bets, and only if the "fair chance" below is more accurate than the market price.

Fair chance (my judgment, written down as rules):
  * Before the game: DraftKings' moneyline with the bookmaker margin removed (weight 3), blended with
    ESPN's matchup model (weight 1) when ESPN has one. Sportsbook lines are usually the sharpest public
    estimate; ESPN's model is a second opinion.
  * During the game: ESPN's live win probability (the pre-game line is stale by then). Live alerts need a
    bigger gap, because ESPN's live model is cruder than the markets.
A game is flagged only if:
  * the fair chance is >= MIN_FAIR,
  * EVERY source on its own also rates the team above the price you'd pay (they agree),
  * and the gap is big enough: >= MIN_EDGE before the game, >= MIN_EDGE_LIVE during it.
Flags are ranked by expected return, and only the best few are sent.
"""
import json
import re
from datetime import datetime, timedelta, timezone

import scanner as S

MIN_FAIR = 0.85          # only teams with at least this fair chance to win
MIN_EDGE = 0.03          # fair chance must beat your all-in price by 3 points before the game...
MIN_EDGE_LIVE = 0.05     # ...and by 5 points during it
MAX_PRICE = 0.97         # above this the payout is too small to be worth the risk
MIN_PRICE = 0.70         # the market must also see a clear favorite (guards against bad data)
MAX_EDGE = 0.15          # a gap bigger than this is almost always bad data or a mismatch, not a bargain
MAX_ALERTS = 3           # send only the top few per scan
DK_WEIGHT, ESPN_WEIGHT = 3, 1

ESPN = "https://site.api.espn.com/apis/site/v2/sports"
ESPN_PATH = {"nba": "basketball/nba", "nhl": "hockey/nhl", "nfl": "football/nfl", "mlb": "baseball/mlb",
             "wnba": "basketball/wnba", "cbb": "basketball/mens-college-basketball",
             "cwbb": "basketball/womens-college-basketball", "cfb": "football/college-football"}
ESPN_GROUPS = {"cbb": "50", "cwbb": "50", "cfb": "80"}   # all Division I / FBS games, not just featured ones


def american_to_prob(odds):
    try:
        x = float(str(odds).replace("+", ""))
    except (TypeError, ValueError):
        return None
    if x == 0:
        return None
    return -x / (-x + 100) if x < 0 else 100 / (x + 100)


LOOKAHEAD_DAYS = 3       # betting lines rarely exist further ahead than this


def devig(p1, p2):
    """Remove the bookmaker's margin with the "power" method: find k so that p1^k + p2^k = 1.
    Books put more of their margin on the underdog, so this is fairer to heavy favorites than
    simply dividing by the total."""
    lo, hi = 1.0, 10.0
    for _ in range(60):
        k = (lo + hi) / 2
        if p1 ** k + p2 ** k > 1:
            lo = k
        else:
            hi = k
    k = (lo + hi) / 2
    return p1 ** k, p2 ** k


def fetch_espn(leagues, days, live_only=False):
    """ESPN games (with DraftKings lines) for the given leagues. ESPN takes one date per request."""
    today = (datetime.now(timezone.utc) - timedelta(hours=5)).date()       # US date
    ahead = 0 if live_only else min(days, LOOKAHEAD_DAYS)
    dates = [today + timedelta(days=k) for k in range(-1 if live_only else 0, int(ahead) + 1)]
    games, seen = [], set()
    for lg in leagues:
        if lg not in ESPN_PATH:
            continue
        for day in dates:
            p = {"dates": f"{day:%Y%m%d}", "limit": 1000}
            if lg in ESPN_GROUPS:
                p["groups"] = ESPN_GROUPS[lg]
            try:
                d = S.get_json(f"{ESPN}/{ESPN_PATH[lg]}/scoreboard", p)
            except Exception as e:
                print(f"  ESPN {lg} {day}: {e}")
                continue
            for ev in d.get("events", []):
                g = espn_game(ev, lg)
                if g and g["id"] not in seen:
                    seen.add(g["id"])
                    games.append(g)
    return games


def espn_game(ev, lg):
    c = (ev.get("competitions") or [{}])[0]
    comps = c.get("competitors") or []
    if len(comps) != 2:
        return None
    state = ((ev.get("status") or {}).get("type") or {}).get("state")   # pre / in / post
    if state == "post":
        return None
    ml = ((c.get("odds") or [{}])[0] or {}).get("moneyline") or {}
    raw = {}
    for side in ("home", "away"):
        o = ml.get(side) or {}
        raw[side] = american_to_prob((o.get("close") or o.get("open") or {}).get("odds"))
    dk = {}
    if raw["home"] and raw["away"]:
        h, a = devig(raw["home"], raw["away"])
        dk = {"home": h, "away": a}
    teams, sides = [], []
    for t in comps:
        info = t.get("team") or {}
        names = [info.get("displayName"), info.get("shortDisplayName"), info.get("location"),
                 f"{info.get('location', '')} {info.get('name', '')}".strip()]
        teams.append(S.team(info.get("abbreviation"), names, 0, info.get("displayName")))
        sides.append(t.get("homeAway"))
    return {"platform": "ESPN", "league": lg, "id": ev.get("id"), "date": S.us_date(ev.get("date")),
            "title": ev.get("name", ""), "state": state, "teams": teams, "sides": sides, "dk": dk}


def espn_extra(g):
    """ESPN's matchup model (pre-game) or live win probability, as {"home": p, "away": p}."""
    try:
        sm = S.get_json(f"{ESPN}/{ESPN_PATH[g['league']]}/summary", {"event": g["id"]})
    except Exception:
        return {}
    if g["state"] == "in":
        wp = sm.get("winprobability") or []
        if wp:
            h = S.num(wp[-1].get("homeWinPercentage"))
            if 0 < h < 1:
                return {"home": h, "away": 1 - h}
        return {}
    pr = sm.get("predictor") or {}
    h = S.num((pr.get("homeTeam") or {}).get("gameProjection"))
    a = S.num((pr.get("awayTeam") or {}).get("gameProjection"))
    if h > 0 and a > 0:
        return {"home": h / (h + a), "away": a / (h + a)}
    return {}


def buy_options(market_teams):
    """How to buy this team winning on each platform (cost includes fees)."""
    out = []
    for mg, team in market_teams:
        m = re.search(r"@([0-9.]+)", team["buy"])
        price = float(m.group(1)) if m else team["cost"]
        out.append({"platform": mg["platform"], "cost": team["cost"], "price": price, "buy": team["buy"],
                    "link": mg["link"], "size": team.get("size")})
    return out


def find(market_games, days, live_only=False):
    """market_games = Kalshi + Polymarket US games (from scanner). Returns alert rows, best first."""
    leagues = sorted({g["league"] for g in market_games})
    espn = fetch_espn(leagues, days, live_only)
    rows = []
    for eg in espn:
        if live_only and eg["state"] != "in":
            continue
        # the same game on Kalshi / Polymarket US, with each side lined up to ESPN's teams
        matched = []
        for mg in market_games:
            if mg["league"] != eg["league"] or not mg["date"] or abs((mg["date"] - eg["date"]).days) > 1:
                continue
            pairs = S.pair_teams(eg, mg)
            if pairs:
                matched.append((mg, pairs))
        if not matched:
            continue
        # cheap pre-check before asking ESPN for more: is either team anywhere near 85%?
        mkt_top = max(t["cost"] for _, prs in matched for _, t in prs)
        dk_top = max(eg["dk"].values()) if eg["dk"] else 0
        if max(mkt_top, dk_top) < MIN_FAIR - 0.10:
            continue
        extra = espn_extra(eg)
        for i in range(2):
            side = eg["sides"][i]
            sources = {}
            if eg["state"] == "in":
                if side in extra:
                    sources["ESPN live win chance"] = extra[side]
            else:
                if side in eg["dk"]:
                    sources["DraftKings (margin removed)"] = eg["dk"][side]
                if side in extra:
                    sources["ESPN model"] = extra[side]
            if not sources:
                continue
            if eg["state"] == "in":
                fair = sources["ESPN live win chance"]
            elif "DraftKings (margin removed)" not in sources:
                continue          # before the game, insist on a real betting line
            else:
                w = {"DraftKings (margin removed)": DK_WEIGHT, "ESPN model": ESPN_WEIGHT}
                fair = sum(sources[k] * w[k] for k in sources) / sum(w[k] for k in sources)
            if fair < MIN_FAIR:
                continue
            opts = buy_options([(mg, next(p[1] for p in prs if p[0] is eg["teams"][i])) for mg, prs in matched])
            opts = [o for o in opts if MIN_PRICE <= o["price"] <= MAX_PRICE]
            if not opts:
                continue
            best = min(opts, key=lambda o: o["cost"])
            edge = fair - best["cost"]
            need = MIN_EDGE_LIVE if eg["state"] == "in" else MIN_EDGE
            if edge < need or edge > MAX_EDGE:
                continue
            if any(p <= best["cost"] for p in sources.values()):
                continue          # every source must agree the price is too low
            rows.append(make_row(eg, i, fair, sources, best, opts, edge))
    rows.sort(key=lambda r: -r["ev_pct"])
    return rows


def make_row(eg, i, fair, sources, best, opts, edge):
    team_name = eg["teams"][i]["buy"]
    other = eg["teams"][1 - i]["buy"]
    live = eg["state"] == "in"
    ev_pct = (fair / best["cost"] - 1) * 100
    stake = S.STAKE_BUDGET
    win_back = stake / best["cost"]
    title = f"{'LIVE ' if live else ''}Undervalued favorite: {team_name} {best['price'] * 100:.0f}c"
    src = "\n".join(f"- {k}: {v * 100:.1f}%" for k, v in sources.items())
    elsewhere = "\n".join(f"- {o['platform']}: {o['price'] * 100:.1f}c" for o in opts if o is not best)
    body = (f"{team_name} vs {other}  [{eg['league'].upper()}]\n"
            f"BUY on {best['platform']}: {re.sub(r' @[0-9.]+', '', best['buy'])} @ {best['price'] * 100:.1f}c "
            f"({best['cost'] * 100:.1f}c with fees)\n"
            f"Fair chance to win: {fair * 100:.1f}%\n{src}\n"
            + (f"Other platform:\n{elsewhere}\n" if elsewhere else "")
            + f"With ${stake:g}: win -> get back ${win_back:.2f} (+${win_back - stake:.2f}); "
            f"lose -> lose ${stake:g}.\n"
            f"Expected return if the fair chance is right: {ev_pct:+.1f}%\n"
            "Not a sure thing - favorites this big still lose about 1 game in "
            f"{max(round(1 / (1 - fair)), 2)}.")
    key = f"fav|{eg['title']}|{team_name}|{'live' if live else 'pre'}"
    return {"type": "fav-live" if live else "favorite", "key": key, "verdict": "favorite",
            "market": f"{team_name} vs {other} [{eg['league'].upper()}]", "ev_pct": round(ev_pct, 2),
            "edge": round(edge, 3), "fair": round(fair, 3), "buy_price": best["price"], "platform": best["platform"],
            "alert": (title, body), "buttons": [(o["platform"], o["link"]) for o in sorted(opts, key=lambda o: o["cost"])]}


def show(rows):
    for r in rows[:10]:
        print(f"  {r['market']}: buy on {r['platform']} @{r['buy_price']:.3f} | fair {r['fair'] * 100:.1f}% | "
              f"edge {r['edge'] * 100:.1f} pts | expected {r['ev_pct']:+.1f}%")
