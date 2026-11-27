#!/usr/bin/env python3
"""
ff_advisor.py - ESPN fantasy football team analyzer.

Pulls your ESPN league and prints:
  1. How your starters stack up against the rest of the league, position by position
  2. Waiver-wire pickups ranked by how much they improve your lineup, each with a suggested drop
  3. Trade ideas that help your lineup without hurting your trade partner's
     (so they have a real chance of being accepted)

Setup:
    pip install espn_api

Usage:
    python ff_advisor.py --league-id 123456 --list-teams
    python ff_advisor.py --league-id 123456 --team-id 4
    python ff_advisor.py --demo            # made-up league, no ESPN account needed

Private leagues need two cookies from a browser that's signed in to ESPN
(DevTools > Application > Cookies > espn.com): espn_s2 and SWID. Pass them with
--espn-s2 / --swid, or set the ESPN_S2 / ESPN_SWID environment variables.
"""

from __future__ import annotations

import argparse
import datetime as dt
import itertools
import os
import random
import statistics
import sys
from dataclasses import dataclass, field

# --------------------------------------------------------------------------- config

DEFAULT_SLOTS = {"QB": 1, "RB": 2, "WR": 2, "TE": 1, "RB/WR/TE": 1, "D/ST": 1, "K": 1}
FLEX_ALIASES = {"OP": "QB/RB/WR/TE", "FLEX": "RB/WR/TE", "SUPERFLEX": "QB/RB/WR/TE"}
IGNORED_SLOTS = {"BE", "IR", "Bench"}
POSITIONS = ["QB", "RB", "WR", "TE", "K", "D/ST"]

# How much of a player's value survives each injury designation (rest-of-season view)
INJURY_FACTOR = {
    "ACTIVE": 1.0, "NORMAL": 1.0, None: 1.0, "": 1.0,
    "QUESTIONABLE": 0.92, "DOUBTFUL": 0.6, "OUT": 0.45,
    "INJURY_RESERVE": 0.2, "SUSPENSION": 0.3,
}

# Blend weights: (season projection, recent form, next-week projection)
WEIGHTS = {"default": (0.5, 0.3, 0.2), "K": (0.2, 0.1, 0.7), "D/ST": (0.2, 0.1, 0.7)}

BENCH_WEIGHT = 0.12      # how much bench depth counts toward a team's score
BENCH_DEPTH = 3          # how many bench players count as depth
RECENT_WEEKS = 3


# --------------------------------------------------------------------------- model

@dataclass
class Player:
    name: str
    pos: str
    pro_team: str = ""
    proj_avg: float = 0.0       # ESPN season projection, points per game
    recent_avg: float = 0.0     # actual points per game over the last few weeks
    next_proj: float = 0.0      # ESPN projection for the coming week
    injury: str | None = None
    owned_pct: float = 0.0
    value: float = 0.0          # blended points-per-game estimate (computed)
    vor: float = 0.0            # value over best free agent at the position (computed)

    def label(self) -> str:
        inj = f" [{self.injury}]" if self.injury and INJURY_FACTOR.get(self.injury, 1.0) < 1.0 else ""
        team = f" {self.pro_team}" if self.pro_team else ""
        return f"{self.name} ({self.pos}{team}){inj}"


@dataclass
class Team:
    team_id: int
    name: str
    roster: list[Player] = field(default_factory=list)


@dataclass
class LeagueData:
    teams: list[Team]
    free_agents: list[Player]
    slots: dict[str, int]
    week: int
    trade_deadline: dt.datetime | None = None


# --------------------------------------------------------------------------- valuation

def compute_value(p: Player) -> float:
    w = WEIGHTS.get(p.pos, WEIGHTS["default"])
    parts = [(w[0], p.proj_avg), (w[1], p.recent_avg), (w[2], p.next_proj)]
    parts = [(wt, v) for wt, v in parts if v and v > 0]
    if not parts:
        return 0.0
    total_w = sum(wt for wt, _ in parts)
    base = sum(wt * v for wt, v in parts) / total_w
    return round(base * INJURY_FACTOR.get(p.injury, 1.0), 2)


def assign_values(data: LeagueData) -> None:
    everyone = [p for t in data.teams for p in t.roster] + data.free_agents
    for p in everyone:
        p.value = compute_value(p)
    # Replacement level = best free agent at each position (what you could get for free)
    repl = {pos: max((p.value for p in data.free_agents if p.pos == pos), default=0.0) for pos in POSITIONS}
    for p in everyone:
        p.vor = round(p.value - repl.get(p.pos, 0.0), 2)


# --------------------------------------------------------------------------- lineups

def slot_positions(slot: str) -> set[str]:
    slot = FLEX_ALIASES.get(slot, slot)
    return set(slot.split("/")) if slot != "D/ST" else {"D/ST"}


def expand_slots(slots: dict[str, int]) -> list[str]:
    out = [s for s, n in slots.items() for _ in range(n) if s not in IGNORED_SLOTS and n > 0]
    # Fill the most restrictive slots first so flex spots get whoever is left
    return sorted(out, key=lambda s: len(slot_positions(s)))


def best_lineup(roster: list[Player], slots: dict[str, int]) -> list[tuple[str, Player | None]]:
    pool = sorted(roster, key=lambda p: p.value, reverse=True)
    used: set[int] = set()
    lineup = []
    for slot in expand_slots(slots):
        ok = slot_positions(slot)
        pick = next((p for p in pool if id(p) not in used and p.pos in ok), None)
        if pick:
            used.add(id(pick))
        lineup.append((slot, pick))
    return lineup


def flex_positions(slots: dict[str, int]) -> set[str]:
    """Positions that can fill a flex spot: the only bench players that count as real depth."""
    flex = set()
    for s in expand_slots(slots):
        ok = slot_positions(s)
        if len(ok) > 1:
            flex |= ok
    return flex or {"RB", "WR"}


def team_score(roster: list[Player], slots: dict[str, int]) -> float:
    lineup = best_lineup(roster, slots)
    starters = {id(p) for _, p in lineup if p}
    start_pts = sum(p.value for _, p in lineup if p)
    depth_pos = flex_positions(slots)
    bench = sorted((p.value for p in roster if id(p) not in starters and p.pos in depth_pos), reverse=True)
    return start_pts + BENCH_WEIGHT * sum(bench[:BENCH_DEPTH])


def starters_value(roster: list[Player], slots: dict[str, int]) -> float:
    return sum(p.value for _, p in best_lineup(roster, slots) if p)


# --------------------------------------------------------------------------- analysis
# Each analysis returns plain data so both the command line and the web app can display it.

@dataclass
class SlotRow:
    slot: str
    player: Player | None
    value: float
    rank: int
    vs_median: float
    verdict: str  # "weak", "strong" or ""


@dataclass
class LineupReport:
    rows: list[SlotRow]
    total: float
    overall_rank: int
    n_teams: int
    needs: list[str]
    bench: list[Player]


@dataclass
class WaiverIdea:
    gain: float
    add: Player
    drop: Player


@dataclass
class StreamTip:
    pos: str
    options: list[Player]
    current: Player | None


@dataclass
class TradeIdea:
    partner: str
    give: tuple[Player, ...]
    get: tuple[Player, ...]
    my_gain: float
    their_gain: float
    must_drop: Player | None = None


def deadline_passed(data: LeagueData) -> bool:
    return bool(data.trade_deadline and data.trade_deadline < dt.datetime.now(dt.timezone.utc))


def lineup_report(data: LeagueData, me: Team) -> LineupReport:
    all_lineups = {t.team_id: best_lineup(t.roster, data.slots) for t in data.teams}
    my_lineup = all_lineups[me.team_id]
    n = len(data.teams)
    rows = []
    for i, (slot, p) in enumerate(my_lineup):
        league_vals = [(lu[i][1].value if lu[i][1] else 0.0) for lu in all_lineups.values()]
        mine = p.value if p else 0.0
        rank = 1 + sum(v > mine for v in league_vals)
        verdict = "weak" if rank > n * 0.6 else ("strong" if rank <= max(1, n // 4) else "")
        rows.append(SlotRow(slot, p, mine, rank, round(mine - statistics.median(league_vals), 1), verdict))
    totals = sorted(((starters_value(t.roster, data.slots), t.team_id) for t in data.teams), reverse=True)
    overall = 1 + [tid for _, tid in totals].index(me.team_id)
    starters = {id(p) for _, p in my_lineup if p}
    bench = sorted((p for p in me.roster if id(p) not in starters), key=lambda p: p.value, reverse=True)
    needs = list(dict.fromkeys(r.slot for r in rows if r.verdict == "weak"))
    return LineupReport(rows, starters_value(me.roster, data.slots), overall, n, needs, bench)


def waiver_ideas(data: LeagueData, me: Team) -> list[WaiverIdea]:
    base = team_score(me.roster, data.slots)
    starters = {id(p) for _, p in best_lineup(me.roster, data.slots)}
    droppable = sorted((p for p in me.roster if id(p) not in starters), key=lambda p: p.value) or \
        sorted(me.roster, key=lambda p: p.value)
    ideas = []
    for fa in data.free_agents:
        if fa.value <= 0 or INJURY_FACTOR.get(fa.injury, 1.0) <= 0.2:
            continue
        best = None
        # Try dropping each of the three least valuable bench players; keep whichever helps most
        for drop in droppable[:3]:
            roster = [p for p in me.roster if p is not drop] + [fa]
            gain = team_score(roster, data.slots) - base
            if best is None or gain > best[0]:
                best = (gain, drop)
        if best and best[0] > 0.05:
            ideas.append(WaiverIdea(round(best[0], 1), fa, best[1]))
    return sorted(ideas, key=lambda w: w.gain, reverse=True)


def stream_tips(data: LeagueData, me: Team) -> list[StreamTip]:
    """Best kicker and defense for next week specifically, if clearly better than yours."""
    tips = []
    for pos in ("D/ST", "K"):
        mine = max((p for p in me.roster if p.pos == pos), key=lambda p: p.next_proj, default=None)
        fas = sorted((p for p in data.free_agents if p.pos == pos), key=lambda p: p.next_proj, reverse=True)[:3]
        if fas and (mine is None or fas[0].next_proj > mine.next_proj + 1):
            tips.append(StreamTip(pos, fas, mine))
    return tips


def trade_ideas(data: LeagueData, me: Team, top: int = 8, max_give: int = 2) -> list[TradeIdea]:
    my_base = team_score(me.roster, data.slots)
    my_tradeable = [p for p in me.roster if p.pos not in ("K", "D/ST") and p.value > 0]
    raw = []
    for other in data.teams:
        if other.team_id == me.team_id:
            continue
        their_base = team_score(other.roster, data.slots)
        their_tradeable = [p for p in other.roster if p.pos not in ("K", "D/ST") and p.value > 0]
        shapes = [(g, r) for g in range(1, max_give + 1) for r in range(1, max_give + 1) if g + r <= 3]
        for g, r in shapes:
            for give in itertools.combinations(my_tradeable, g):
                give_vor = sum(max(p.vor, 0) for p in give)
                for get in itertools.combinations(their_tradeable, r):
                    get_vor = sum(max(p.vor, 0) for p in get)
                    # Fairness: they shouldn't be giving up much more market value than they receive
                    if get_vor > give_vor * 1.15 + 0.5:
                        continue
                    my_new = [p for p in me.roster if p not in give] + list(get)
                    their_new = [p for p in other.roster if p not in get] + list(give)
                    my_gain = team_score(my_new, data.slots) - my_base
                    their_gain = team_score(their_new, data.slots) - their_base
                    if my_gain < 0.5 or their_gain < 0.2:
                        continue
                    score = my_gain + 0.5 * their_gain - 0.1 * (g + r)
                    raw.append((score, my_gain, their_gain, other, give, get))
    raw.sort(key=lambda x: x[0], reverse=True)
    starters = {id(p) for _, p in best_lineup(me.roster, data.slots)}
    seen: set = set()
    per_partner: dict[int, int] = {}
    out = []
    for _, my_gain, their_gain, other, give, get in raw:
        key = frozenset(id(p) for p in give + get)
        anchor = (other.team_id, frozenset(id(p) for p in get))  # skip near-duplicates
        if key in seen or anchor in seen or per_partner.get(other.team_id, 0) >= 2:
            continue
        seen.update({key, anchor})
        per_partner[other.team_id] = per_partner.get(other.team_id, 0) + 1
        must_drop = None
        if len(get) > len(give):
            bench = sorted((p for p in me.roster if id(p) not in starters and p not in give), key=lambda p: p.value)
            must_drop = bench[0] if bench else None
        out.append(TradeIdea(other.name, give, get, round(my_gain, 1), round(their_gain, 1), must_drop))
        if len(out) >= top:
            break
    return out


# --------------------------------------------------------------------------- text output (command line)

def _header(title: str) -> list[str]:
    return ["", "=" * 70, title, "=" * 70]


def position_report(data: LeagueData, me: Team) -> list[str]:
    r = lineup_report(data, me)
    lines = _header(f"YOUR LINEUP vs THE LEAGUE  (week {data.week}, projected points per game)")
    for row in r.rows:
        flag = {"weak": "  <-- weak spot", "strong": "  strong"}.get(row.verdict, "")
        who = row.player.label() if row.player else "(empty)"
        lines.append(f"{row.slot:<9} {who:<38} {row.value:5.1f}  rank {row.rank:>2}/{r.n_teams}  "
                     f"({row.vs_median:+.1f} vs median){flag}")
    lines.append(f"\nOverall starting lineup: {r.total:.1f} pts/game, #{r.overall_rank} of {r.n_teams}")
    if r.needs:
        lines.append(f"Biggest needs: {', '.join(r.needs)}")
    if r.bench:
        lines.append("Bench: " + ", ".join(f"{p.name} {p.value:.1f}" for p in r.bench))
    return lines


def waiver_suggestions(data: LeagueData, me: Team, top: int) -> list[str]:
    lines = _header("WAIVER WIRE PICKUPS  (gain = points/game added to your team score)")
    ideas = waiver_ideas(data, me)
    if not ideas:
        lines.append("Nothing on the wire beats your current roster. Nice.")
    for w in ideas[:top]:
        lines.append(f"+{w.gain:4.1f}  ADD {w.add.label():<40} DROP {w.drop.name}  "
                     f"(value {w.add.value:.1f} vs {w.drop.value:.1f}, {w.add.owned_pct:.0f}% owned)")
    for t in stream_tips(data, me):
        cur = f"{t.current.name} {t.current.next_proj:.1f}" if t.current else "none"
        lines.append(f"Stream {t.pos} this week: " + ", ".join(f"{p.name} {p.next_proj:.1f}" for p in t.options)
                     + f"  (yours: {cur})")
    return lines


def trade_suggestions(data: LeagueData, me: Team, top: int, max_give: int = 2) -> list[str]:
    lines = _header("TRADE IDEAS  (both lineups improve; values in points/game)")
    if deadline_passed(data):
        lines.append(f"Heads up: your league's trade deadline was {data.trade_deadline:%b %d}. "
                     "These are for reference only.")
    ideas = trade_ideas(data, me, top, max_give)
    for t in ideas:
        lines.append(f"\nWith {t.partner}:")
        lines.append("   You give: " + " + ".join(f"{p.label()} {p.value:.1f}" for p in t.give))
        lines.append("   You get:  " + " + ".join(f"{p.label()} {p.value:.1f}" for p in t.get))
        note = f"  (you'd need to drop {t.must_drop.name})" if t.must_drop else ""
        lines.append(f"   Your team +{t.my_gain:.1f}, theirs +{t.their_gain:.1f}{note}")
    if not ideas:
        lines.append("No win-win trades found. Your roster may already fit together well, "
                     "or try --max-give 3.")
    return lines


# --------------------------------------------------------------------------- ESPN loading

def _espn_player(p, week: int) -> Player:
    stats = getattr(p, "stats", {}) or {}
    recent = [stats[w].get("points") for w in range(max(1, week - RECENT_WEEKS), week)
              if w in stats and stats[w].get("points") is not None]
    nxt = (stats.get(week) or {}).get("projected_points") or 0.0
    return Player(
        name=p.name,
        pos=getattr(p, "position", "") or "",
        pro_team=getattr(p, "proTeam", "") or "",
        proj_avg=float(getattr(p, "projected_avg_points", 0) or 0),
        recent_avg=float(statistics.mean(recent)) if recent else float(getattr(p, "avg_points", 0) or 0),
        next_proj=float(nxt),
        injury=getattr(p, "injuryStatus", None),
        owned_pct=float(getattr(p, "percent_owned", 0) or 0),
    )


def load_espn(league_id: int, year: int, espn_s2: str | None, swid: str | None, fa_per_pos: int) -> LeagueData:
    try:
        from espn_api.football import League
    except ImportError:
        sys.exit("Missing dependency. Run:  pip install espn_api")
    try:
        league = League(league_id=league_id, year=year, espn_s2=espn_s2, swid=swid)
    except Exception as e:  # espn_api raises its own exceptions for 401/404
        sys.exit(f"Couldn't load league {league_id}: {e}\n"
                 "If it's a private league, pass --espn-s2 and --swid (see top of this file).")
    week = league.current_week
    teams = [Team(t.team_id, t.team_name, [_espn_player(p, week) for p in t.roster]) for t in league.teams]
    fas, seen = [], set()
    for pos in POSITIONS:
        try:
            for p in league.free_agents(size=fa_per_pos, position=pos):
                if p.playerId not in seen:
                    seen.add(p.playerId)
                    fas.append(_espn_player(p, week))
        except Exception as e:
            print(f"(couldn't fetch free agents at {pos}: {e})", file=sys.stderr)
    settings = league.settings
    raw_slots = getattr(settings, "position_slot_counts", None) or {}
    slots = {s: n for s, n in raw_slots.items() if n and s not in IGNORED_SLOTS} or DEFAULT_SLOTS
    deadline = None
    raw_deadline = getattr(settings, "trade_deadline", None)
    if raw_deadline:
        try:
            deadline = dt.datetime.fromtimestamp(int(raw_deadline) / 1000, tz=dt.timezone.utc)
        except (TypeError, ValueError):
            pass
    return LeagueData(teams=teams, free_agents=fas, slots=slots, week=week, trade_deadline=deadline)


# --------------------------------------------------------------------------- demo data

def make_demo(seed: int = 7) -> LeagueData:
    rng = random.Random(seed)
    nfl = ["BUF", "KC", "PHI", "DET", "SF", "BAL", "CIN", "MIA", "DAL", "GB", "LAR", "HOU", "MIN", "SEA"]
    tiers = {"QB": (22, 3.5), "RB": (13, 5), "WR": (13, 5), "TE": (9, 3.5), "K": (8, 1.5), "D/ST": (7, 2.5)}
    counts = {"QB": 30, "RB": 70, "WR": 85, "TE": 30, "K": 20, "D/ST": 20}
    pool = []
    for pos, n in counts.items():
        mean, sd = tiers[pos]
        for i in range(n):
            proj = max(1.0, rng.gauss(mean + sd * (1 - i / n) * 1.5 - sd * 0.5, sd * 0.4))
            injury = rng.choices(["ACTIVE", "QUESTIONABLE", "OUT", "INJURY_RESERVE"], [85, 8, 4, 3])[0]
            pool.append(Player(
                name=f"Demo {pos.replace('/', '')} {i + 1:02d}", pos=pos, pro_team=rng.choice(nfl),
                proj_avg=round(proj, 1), recent_avg=round(max(0, proj + rng.gauss(0, sd * 0.6)), 1),
                next_proj=round(max(0, proj + rng.gauss(0, sd * 0.4)), 1), injury=injury,
            ))
    rng.shuffle(pool)
    by_pos = {pos: sorted([p for p in pool if p.pos == pos], key=lambda p: -p.proj_avg) for pos in counts}
    names = ["Your Team", "Gridiron Gurus", "Touchdown Tyrants", "Fourth & Long", "Red Zone Rebels",
             "Blitz Brigade", "End Zone Elite", "Hail Mary Heroes", "Pigskin Pirates", "Sack Lunch"]
    teams = [Team(i + 1, nm) for i, nm in enumerate(names)]
    need = {"QB": 2, "RB": 5, "WR": 5, "TE": 2, "K": 1, "D/ST": 1}
    for pos, k in need.items():
        for rnd in range(k):  # snake-ish draft by position
            order = teams if rnd % 2 == 0 else teams[::-1]
            for t in order:
                pick = by_pos[pos].pop(rng.randrange(min(3, len(by_pos[pos]))))
                t.roster.append(pick)
    fas = [p for ps in by_pos.values() for p in ps]
    for p in fas:
        p.owned_pct = round(rng.uniform(0, 30), 0)
    for p in rng.sample([p for p in fas if p.pos in ("RB", "WR", "TE")], 4):  # a few breakouts
        p.recent_avg, p.next_proj, p.proj_avg = p.proj_avg * 2.6, p.proj_avg * 1.9, p.proj_avg * 1.4
        p.injury, p.owned_pct = "ACTIVE", round(rng.uniform(20, 45), 0)
    for t in teams:
        for p in t.roster:
            p.owned_pct = round(rng.uniform(40, 100), 0)
    return LeagueData(teams=teams, free_agents=fas, slots=dict(DEFAULT_SLOTS), week=13)


# --------------------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser(description="Analyze your ESPN fantasy football team.")
    ap.add_argument("--league-id", type=int, help="from your league URL: ...?leagueId=XXXXXX")
    ap.add_argument("--year", type=int, default=dt.date.today().year if dt.date.today().month >= 8
                    else dt.date.today().year - 1, help="season year (default: current season)")
    ap.add_argument("--team-id", type=int, help="your team's ID (see --list-teams)")
    ap.add_argument("--team-name", help="or part of your team's name")
    ap.add_argument("--espn-s2", default=os.environ.get("ESPN_S2"))
    ap.add_argument("--swid", default=os.environ.get("ESPN_SWID"))
    ap.add_argument("--list-teams", action="store_true", help="print team IDs and exit")
    ap.add_argument("--top", type=int, default=8, help="how many suggestions per section")
    ap.add_argument("--max-give", type=int, default=2, help="max players on each side of a trade")
    ap.add_argument("--fa-per-pos", type=int, default=40, help="free agents to scan per position")
    ap.add_argument("--no-trades", action="store_true", help="skip trade search (it's the slow part)")
    ap.add_argument("--demo", action="store_true", help="run on a made-up league")
    args = ap.parse_args()

    if args.demo:
        data = make_demo()
        args.team_id = args.team_id or 1
    elif args.league_id:
        data = load_espn(args.league_id, args.year, args.espn_s2, args.swid, args.fa_per_pos)
    else:
        ap.error("pass --league-id (or --demo to try it out)")

    if args.list_teams or not (args.team_id or args.team_name):
        print("Teams in this league:")
        for t in data.teams:
            print(f"  --team-id {t.team_id:<3} {t.name}")
        if not args.list_teams:
            print("\nRe-run with --team-id N (or --team-name) to analyze your team.")
        return

    if args.team_id:
        me = next((t for t in data.teams if t.team_id == args.team_id), None)
    else:
        me = next((t for t in data.teams if args.team_name.lower() in t.name.lower()), None)
    if not me:
        sys.exit("Couldn't find that team. Use --list-teams to see IDs.")

    assign_values(data)
    out = [f"Analyzing {me.name}  |  {len(data.teams)} teams  |  {len(data.free_agents)} free agents scanned"]
    out += position_report(data, me)
    out += waiver_suggestions(data, me, args.top)
    if not args.no_trades:
        out += trade_suggestions(data, me, args.top, args.max_give)
    out += ["", "Values blend ESPN's season projection, last-3-week scoring and next week's projection,",
            "discounted for injuries. Treat these as a starting point, not gospel: check news first."]
    print("\n".join(out))


if __name__ == "__main__":
    main()
