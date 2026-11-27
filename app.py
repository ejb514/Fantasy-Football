"""
Fantasy Advisor - phone-friendly web app for ff_advisor.py.

Runs on Streamlit Community Cloud (free). See the setup guide for deployment.
Private-league cookies go in the app's Secrets settings:
    ESPN_S2 = "..."
    ESPN_SWID = "{...}"
"""

import datetime as dt

import streamlit as st

import ff_advisor as ff

st.set_page_config(page_title="Fantasy Advisor", page_icon="🏈", layout="centered")


def secret(name: str) -> str | None:
    try:
        return st.secrets.get(name) or None
    except Exception:  # no secrets configured
        return None


@st.cache_data(ttl=1800, show_spinner=False)
def load(league_id: int, year: int, s2: str | None, swid: str | None) -> ff.LeagueData:
    return ff.load_espn(league_id, year, s2, swid, fa_per_pos=40)


@st.cache_data(show_spinner=False)
def load_demo() -> ff.LeagueData:
    return ff.make_demo()


def player_line(p: ff.Player, metric: float | None = None) -> str:
    inj = f" · :red[{p.injury.replace('_', ' ').title()}]" if p.injury and ff.INJURY_FACTOR.get(p.injury, 1) < 1 else ""
    pts = f" · {metric if metric is not None else p.value:.1f}" if (metric or p.value) else ""
    return f"**{p.name}** ({p.pos}{' ' + p.pro_team if p.pro_team else ''}){pts}{inj}"


SLOT_NAMES = {"RB/WR/TE": "FLEX", "OP": "SUPERFLEX", "QB/RB/WR/TE": "SUPERFLEX"}


def slot_name(s: str) -> str:
    return SLOT_NAMES.get(s, s)


def ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


# ------------------------------------------------------------------ settings

st.title("🏈 Fantasy Advisor")
qp = st.query_params
today = dt.date.today()
default_year = today.year if today.month >= 8 else today.year - 1

demo = st.toggle("Demo mode (made-up league)", value=qp.get("demo") == "1")

if demo:
    data = load_demo()
else:
    league_id = st.text_input("ESPN league ID", value=qp.get("league", ""),
                              help="In your league's URL after leagueId=")
    with st.expander("More settings"):
        year = st.number_input("Season", value=int(qp.get("year", default_year)), step=1)
        s2_in = st.text_input("espn_s2 cookie (private leagues)", type="password",
                              help="Better: save it as ESPN_S2 in the app's Secrets settings")
        swid_in = st.text_input("SWID cookie (private leagues)", type="password",
                                help="Better: save it as ESPN_SWID in the app's Secrets settings")
    if not league_id.strip().isdigit():
        st.info("Enter your league ID to get started, or turn on demo mode to look around.")
        st.stop()
    s2 = s2_in or secret("ESPN_S2")
    swid = swid_in or secret("ESPN_SWID")
    try:
        with st.spinner("Loading your league from ESPN…"):
            data = load(int(league_id), int(year), s2, swid)
    except SystemExit as e:  # ff_advisor exits with a readable message on load failures
        st.error(str(e))
        st.stop()
    qp["league"] = league_id.strip()
    if int(year) != default_year:
        qp["year"] = str(int(year))

teams = {t.team_id: t for t in data.teams}
ids = list(teams)
saved = qp.get("team")
start = ids.index(int(saved)) if saved and saved.isdigit() and int(saved) in teams else 0
team_id = st.selectbox("Your team", ids, index=start, format_func=lambda i: teams[i].name)
qp["team"] = str(team_id)
if demo:
    qp["demo"] = "1"
elif "demo" in qp:
    del qp["demo"]
me = teams[team_id]

ff.assign_values(data)
st.caption(f"Week {data.week} · {len(data.teams)} teams · {len(data.free_agents)} free agents scanned. "
           "Tip: add this page to your home screen; it remembers your league and team.")

# ------------------------------------------------------------------ tabs

tab_lineup, tab_wire, tab_trades = st.tabs(["Lineup", "Pickups", "Trades"])

with tab_lineup:
    r = ff.lineup_report(data, me)
    c1, c2 = st.columns(2)
    c1.metric("Starters", f"{r.total:.1f} pts/game")
    c2.metric("League rank", f"{ordinal(r.overall_rank)} of {r.n_teams}")
    if r.needs:
        st.warning("Biggest needs: " + ", ".join(dict.fromkeys(slot_name(n) for n in r.needs)))
    for row in r.rows:
        icon = {"weak": "🔴", "strong": "🟢"}.get(row.verdict, "⚪")
        who = player_line(row.player) if row.player else "_empty_"
        st.markdown(f"{icon} `{slot_name(row.slot)}` {who}  \n"
                    f"<small>{ordinal(row.rank)} of {r.n_teams} · {row.vs_median:+.1f} vs league median</small>",
                    unsafe_allow_html=True)
    if r.bench:
        st.subheader("Bench")
        for p in r.bench:
            st.markdown("- " + player_line(p))

with tab_wire:
    ideas = ff.waiver_ideas(data, me)
    if not ideas:
        st.success("Nothing on the wire beats your current roster.")
    for w in ideas[:10]:
        with st.container(border=True):
            st.markdown(f"### +{w.gain:.1f} pts/game")
            st.markdown(f"➕ Add {player_line(w.add)}  \n"
                        f"➖ Drop {player_line(w.drop)}  \n"
                        f"<small>{w.add.owned_pct:.0f}% owned in ESPN leagues</small>", unsafe_allow_html=True)
    tips = ff.stream_tips(data, me)
    if tips:
        st.subheader("Stream this week")
        for t in tips:
            yours = f"{t.current.name} ({t.current.next_proj:.1f})" if t.current else "none"
            st.markdown(f"**{t.pos}**: " + ", ".join(f"{p.name} ({p.next_proj:.1f})" for p in t.options)
                        + f"  \n<small>Yours: {yours}</small>", unsafe_allow_html=True)

with tab_trades:
    if ff.deadline_passed(data):
        st.warning(f"Your league's trade deadline was {data.trade_deadline:%b %d}. "
                   "These are for reference only.")
    max_give = st.radio("Players per side", [2, 3], horizontal=True,
                        help="3 finds more combinations but takes longer")
    with st.spinner("Searching every roster for win-win trades…"):
        trades = ff.trade_ideas(data, me, top=8, max_give=max_give)
    if not trades:
        st.info("No win-win trades found. Your roster may already fit together well.")
    for t in trades:
        with st.container(border=True):
            st.markdown(f"**With {t.partner}** · you +{t.my_gain:.1f}, them +{t.their_gain:.1f}")
            st.markdown("You give:  \n" + "  \n".join(player_line(p) for p in t.give))
            st.markdown("You get:  \n" + "  \n".join(player_line(p) for p in t.get))
            if t.must_drop:
                st.caption(f"You'd need to drop {t.must_drop.name} to make room.")

st.divider()
st.caption("Values blend ESPN's season projection, recent scoring and next week's projection, "
           "discounted for injuries. A starting point, not gospel: check the news first.")
