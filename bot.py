"""CBB Edge Telegram bot.
Runs every few minutes on GitHub Actions. Reads the night's card from the
published Edge Strategy tab, watches DraftKings lines and live ESPN scores,
and texts you on Telegram.
"""
import csv, io, json, os, re, difflib, random
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import requests

TOKEN = os.environ["TELEGRAM_TOKEN"].strip()
CHATS = [c.strip() for c in os.environ["TELEGRAM_CHAT_ID"].split(",") if c.strip()]  # one or more chat IDs, comma separated
CARD_URL = os.environ["CARD_CSV_URL"].strip()
STATE_FILE = "state/state.json"
ET = ZoneInfo("America/New_York")
ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/"
ACCOUNTS = [("$25k", 250), ("$10k", 100)]   # name, bet size
MOVE_PTS = 1.0        # alert when the line moves this many points
MOVE_CENTS = 10       # or the juice moves this many cents
SWEAT_SECS = 300      # last 5 minutes
SWEAT_SPREAD = 3      # within 3 points of the number
SWEAT_TOTAL = 4       # projected total within 4 of the number

# Torvik/KenPom names on the card -> ESPN names, where they differ
ALIAS = {
    "UMKC": "Kansas City", "Tennessee Martin": "UT Martin", "Nicholls St.": "Nicholls",
    "McNeese St.": "McNeese", "SIU Edwardsville": "SIUE", "N.C. State": "NC State",
    "Southeast Missouri St.": "SE Missouri", "Cal St. Northridge": "CSU Northridge",
    "Cal St. Fullerton": "Fullerton", "Cal St. Bakersfield": "Bakersfield",
    "Louisiana Monroe": "UL Monroe", "Texas A&M Corpus Chris": "Texas A&M-CC",
    "Maryland Eastern Shore": "MD Eastern", "Mississippi": "Ole Miss",
    "Miami FL": "Miami", "Nebraska Omaha": "Omaha", "LIU": "Long Island",
    "Illinois Chicago": "UIC", "Fairleigh Dickinson": "FDU", "Connecticut": "UConn",
    "Gardner Webb": "Gardner-Webb", "Bethune Cookman": "Bethune", "New Orleans": "LSU N Orleans",
    "Loyola Marymount": "LMU", "Cal Baptist": "CA Baptist", "East Tennessee St.": "ETSU",
    "Middle Tennessee": "MTSU", "Appalachian St.": "App State", "Jacksonville St.": "Jax State",
    "USC Upstate": "SC Upstate", "South Carolina St.": "SC State", "Florida Gulf Coast": "FGCU",
    "Florida Atlantic": "FAU", "Abilene Christian": "Abilene Chrstn",
}

# ---------------------------------------------------------------- helpers
def now(): return datetime.now(ET)
def load_state():
    try: return json.load(open(STATE_FILE))
    except Exception: return {"sent": {}, "lines": {}, "posted": {}}
def save_state(s):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    json.dump(s, open(STATE_FILE, "w"), indent=1)

def send(text):
    ok = False
    for chat in CHATS:
        r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                          data={"chat_id": chat, "text": text, "parse_mode": "HTML",
                                "disable_web_page_preview": "true"}, timeout=20)
        if r.ok: ok = True
        else: print("telegram error", chat, r.status_code, r.text[:200])
    return ok

def once(state, key, text):
    """Send a message only the first time for this key."""
    if key in state["sent"]: return
    if send(text): state["sent"][key] = now().isoformat()

def get(url):
    r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status(); return r

def num(x):
    try: return float(str(x).replace("+", "").replace("o", "").replace("u", ""))
    except Exception: return None

def norm(n):
    n = n.lower().replace("&", " and ").replace("st.", "state").replace("saint ", "st ")
    n = re.sub(r"[^a-z0-9 ]", " ", n)
    return re.sub(r"\s+", " ", n).strip()

def fmt_line(x): return f"{x:+g}"
def fmt_odds(o): return f"{int(o):+d}" if o is not None else ""
def payout(odds, stake):
    return stake * (100 / -odds if odds < 0 else odds / 100)

# ---------------------------------------------------------------- card
def read_card():
    """Return {date: [pick, ...]} from the published Edge Strategy tab."""
    text = get(CARD_URL).text
    out = {}
    for r in csv.reader(io.StringIO(text)):
        if len(r) < 6 or not re.match(r"^\d{1,2}/\d{1,2}/\d{4}$", r[0].strip()): continue
        d = datetime.strptime(r[0].strip(), "%m/%d/%Y").date().isoformat()
        line, odds = num(r[3]), num(r[4])
        if line is None or odds is None: continue
        away, _, home = r[1].partition(" at ")
        out.setdefault(d, []).append({
            "date": d, "matchup": r[1].strip(), "away": away.strip(), "home": home.strip(),
            "pick": r[2].strip(), "line": line, "odds": odds,
            "edge": num(r[6]) if len(r) > 6 else None,
        })
    return out

def is_total(p): return p["pick"] in ("Over", "Under")
def label(p):
    if is_total(p): return f"{p['away']} vs {p['home']} {p['pick']} {p['line']:g}"
    return f"{p['pick']} {fmt_line(p['line'])}"

# ---------------------------------------------------------------- espn
_sb = {}
def scoreboard(d):
    if d not in _sb:
        _sb[d] = get(ESPN + f"scoreboard?dates={d.replace('-', '')}&groups=50&limit=400").json().get("events", [])
    return _sb[d]

def team_names(c):
    t = c["team"]
    return [t.get(k, "") for k in ("shortDisplayName", "location", "displayName", "abbreviation")]

def match_score(card_name, names):
    target = norm(ALIAS.get(card_name, card_name))
    best = 0
    for n in names:
        nn = norm(n)
        if not nn: continue
        if nn == target: return 1.0
        best = max(best, difflib.SequenceMatcher(None, nn, target).ratio())
    return best

def find_game(p):
    best, bestscore = None, 0
    for e in scoreboard(p["date"]):
        cs = e["competitions"][0]["competitors"]
        h = next(c for c in cs if c["homeAway"] == "home"); a = next(c for c in cs if c["homeAway"] == "away")
        s1 = match_score(p["away"], team_names(a)) + match_score(p["home"], team_names(h))
        s2 = match_score(p["away"], team_names(h)) + match_score(p["home"], team_names(a))  # neutral flips
        sc = max(s1, s2)
        if sc > bestscore: best, bestscore = e, sc
    return best if bestscore >= 1.4 else None

def sides(e, p):
    """Return (pick_competitor, other_competitor, pick_is_home) for a spread pick."""
    cs = e["competitions"][0]["competitors"]
    h = next(c for c in cs if c["homeAway"] == "home"); a = next(c for c in cs if c["homeAway"] == "away")
    if match_score(p["pick"], team_names(h)) >= match_score(p["pick"], team_names(a)):
        return h, a, True
    return a, h, False

def dk_line(e, p):
    """Current DraftKings line and odds for this pick, from the game summary."""
    s = get(ESPN + f"summary?event={e['id']}").json()
    pc = next((x for x in s.get("pickcenter", []) if "draft" in (x.get("provider", {}).get("name", "").lower())), None)
    if not pc: return None, None
    if is_total(p):
        ln = num(pc.get("overUnder"))
        od = num(pc.get("overOdds" if p["pick"] == "Over" else "underOdds"))
        return ln, od
    _, _, home = sides(e, p)
    sp = num(pc.get("spread"))
    if sp is None: return None, None
    ln = sp if home else -sp
    od = num(((pc.get("homeTeamOdds") if home else pc.get("awayTeamOdds")) or {}).get("spreadOdds"))
    return ln, od

def clock_secs(st):
    m = re.match(r"(\d+):(\d+)", st.get("displayClock", "0:00"))
    return int(m.group(1)) * 60 + int(m.group(2)) if m else 0

def margin(e, p):
    """How far the bet is winning (+) or losing (-) right now, and a short score string."""
    cs = e["competitions"][0]["competitors"]
    h = next(c for c in cs if c["homeAway"] == "home"); a = next(c for c in cs if c["homeAway"] == "away")
    hs, as_ = int(h.get("score") or 0), int(a.get("score") or 0)
    score = f"{a['team']['shortDisplayName']} {as_}, {h['team']['shortDisplayName']} {hs}"
    if is_total(p):
        pts = hs + as_
        return (pts - p["line"] if p["pick"] == "Over" else p["line"] - pts), score, pts
    me, other, _ = sides(e, p)
    return int(me.get("score") or 0) - int(other.get("score") or 0) + p["line"], score, None

# --------------------------------------------------------------- jobs
def card_posted(state, d, picks):
    if state["sent"].get(f"card|{d}"): return
    day = datetime.fromisoformat(d).strftime("%a %-m/%-d").upper()
    lines = [f"<b>{day} CARD · {len(picks)} plays</b>", ""]
    for i, p in enumerate(sorted(picks, key=lambda x: -(x["edge"] or 0)), 1):
        fire = " 🔥" if i <= 2 else ""
        lines.append(f"{i}. <b>{label(p)}</b> ({fmt_odds(p['odds'])}){fire}")
        if not is_total(p): lines.append(f"    {p['matchup']}")
    lines += ["", say("card")]
    once(state, f"card|{d}", "\n".join(lines))

# --------------------------------------------------------------- phrases
# a random one gets picked each time so it doesn't read like a bot
P = {
    "card": ["1u each lock these fuckers in", "1u each. get your bets in", "1u a piece lets eat",
             "1u each dont be late on these", "1u each.. tail or regret it"],
    "move_ours": ["we're beating the fuckin market AGAIN", "books are chasing us lmao", "told yall to get in early",
                  "market agrees with us.. as it should", "CLV merchants"],
    "move_against": ["who gives a fuck still riding", "doesnt matter we got the better number earlier.. riding",
                     "market can cry about it", "unbothered. still love it"],
    "move_juice": ["same number just the juice moving nothing to cry about", "just juice moving, number's the same",
                   "books fuckin with the juice, number didnt move"],
    "tip": ["lets fuckin RIDE", "here we go", "LFG", "lock in boys", "showtime"],
    # halftime
    "h_sp_up": ["cooking these clowns", "right where we want it", "just keep doing this for 20 more", "covering with room to spare"],
    "h_sp_dn": ["need a big fuckin 2nd half", "gotta wake the fuck up", "20 min to fix it", "need a run out of the locker room"],
    "h_sp_even": ["coin flip half fuck it", "its a game, 2nd half decides it"],
    "h_ov_up": ["points coming in bunches", "shootout loading", "keep chucking boys", "scoreboard working for us"],
    "h_ov_dn": ["need these fuckers to start hitting", "someone make a shot PLEASE", "need some pace, too slow", "gonna need a track meet"],
    "h_un_up": ["rock fight, love to see it", "nobody can score lmao", "grinding just how we like it", "bricks everywhere"],
    "h_un_dn": ["need these fuckers to slow down", "play some defense PLEASE", "need a rock fight 2nd half", "too many buckets, need em to cool off"],
    "h_tot_even": ["pace is dead on the number", "coin flip 2nd half"],
    # last 5 minutes
    "s_sp_up": ["HOLD the fuck on", "dont fuckin choke", "bleed the clock"],
    "s_sp_dn": ["need a fuckin bucket", "need a stop and a score"],
    "s_sp_even": ["brutal as fuck", "right on the number.. sick", "this is gonna come down to the last shot"],
    "s_ov_dn": ["need a couple quick buckets", "foul and hit free throws lets go", "keep shooting"],
    "s_ov_up": ["just keep scoring", "free throws gonna push it over"],
    "s_un_dn": ["STOP FOULING", "run the clock out", "miss these free throws please"],
    "s_un_up": ["just dribble it out", "no garbage threes please"],
    "win": ["never fuckin doubted it", "too easy", "cash it", "money", "pay me"],
    "loss": ["fuck it onto the next", "happens. next one", "shake it off", "variance. we move"],
    "push": ["money back", "push.. whatever", "nobody wins"],
    "recap_w": ["W NIGHT bag fuckin secured", "another W night", "printing", "books in shambles"],
    "recap_l": ["rough one fuck it same process tmrw", "L night. trust the process", "bad night happens, long run is what matters"],
    "recap_even": ["broke even fuck it we move", "even night. we move"],
    "lines_up": ["cards cooking stay ready", "card drops soon", "running the numbers now"],
}
def say(k): return random.choice(P[k])

# alerts that happen at the same time get grouped into one message
_buf = {}
def queue(kind, key, text):
    _buf.setdefault(kind, []).append((key, text))

def flush(state):
    heads = {"move": "LINE MOVES", "tip": "JUST TIPPED", "half": "HALFTIME", "sweat": "SWEAT ALERT", "final": "FINALS"}
    for kind in ("move", "tip", "half", "sweat", "final"):
        items = [(k, t) for k, t in _buf.get(kind, []) if k not in state["sent"]]
        if not items: continue
        if len(items) == 1:
            text = items[0][1]
            if kind == "tip": text = f"<b>{text}</b> just tipped {say('tip')}"
        else:
            body = "\n\n".join(t for _, t in items) if kind != "tip" else "\n".join(f"<b>{t}</b>" for _, t in items)
            text = f"<b>{heads[kind]} ({len(items)})</b>\n\n{body}"
            if kind == "tip": text += f"\n\n{say('tip')}"
        if send(text):
            for k, _ in items: state["sent"][k] = now().isoformat()
    _buf.clear()

def line_moves(state, p, e):
    st = e["competitions"][0]["status"]["type"]["state"]
    if st != "pre": return
    ln, od = dk_line(e, p)
    if ln is None: return
    key = f"{p['date']}|{label(p)}"
    last = state["lines"].get(key, {"line": p["line"], "odds": p["odds"]})
    dl, do = ln - last["line"], (od - last["odds"]) if od is not None and last["odds"] is not None else 0
    if abs(dl) < MOVE_PTS and abs(do) < MOVE_CENTS: return
    # good for us: spread pick getting more points / laying fewer, under total going up, over total going down
    vs_bet = ln - p["line"]
    if is_total(p): ours = (vs_bet < 0) if p["pick"] == "Under" else (vs_bet > 0)
    else: ours = vs_bet < 0
    if vs_bet == 0: tag = say("move_juice")
    elif ours: tag = f"moved {abs(vs_bet):g} our way.. {say('move_ours')}"
    else: tag = f"moved {abs(vs_bet):g} against us {say('move_against')}"
    now_s = f"{ln:g}" if is_total(p) else fmt_line(ln)
    got = f"{p['line']:g}" if is_total(p) else fmt_line(p['line'])
    queue("move", f"move|{key}|{ln:g}|{od}", f"<b>{label(p)}</b>\nwe got {got} ({fmt_odds(p['odds'])}) its {now_s} ({fmt_odds(od)}) now\n{tag}")
    state["lines"][key] = {"line": ln, "odds": od}

def live(state, p, e):
    c = e["competitions"][0]; st = c["status"]; t = st["type"]
    key = f"{p['date']}|{label(p)}"
    if t["state"] == "pre": return
    m, score, pts = margin(e, p)
    if t["state"] == "in":
        queue("tip", f"tip|{key}", label(p))
        period, secs = st.get("period", 1), clock_secs(st)
        halftime = t.get("name") == "STATUS_HALFTIME"
        # spreads: m is how much we're covering by. totals: judge by pace, not points so far
        if is_total(p):
            elapsed = 1200 if halftime else ((period - 1) * 1200 + (1200 - secs) if period <= 2 else 2400)
            proj = pts / elapsed * 2400 if elapsed else pts
            m = round((proj - p["line"]) if p["pick"] == "Over" else (p["line"] - proj), 1)
            where = f"on pace for {proj:.0f}, line's {p['line']:g}\n"
            tag = lambda n: f"{abs(n):g} {'under' if (p['pick'] == 'Under') == (n > 0) else 'over'} pace"
        else:
            where = ""
            tag = lambda n: f"{abs(n):g} on the number"
            if halftime:
                # judge by pace: a -14 fav up 7 at the half is right where it needs to be
                lead = m - p["line"]
                pace = 2 * lead
                m = pace + p["line"]
                team = p["pick"]
                where = f"{team} {'up' if lead > 0 else ('down' if lead < 0 else 'tied')}{'' if lead == 0 else f' {abs(lead):g}'}, pacing to {'win' if pace > 0 else 'lose'} by {abs(pace):g}\n" if pace else f"{team} tied, pacing even\n"
                tag = lambda n: f"{abs(n):g} on pace"
        # which phrase pool fits: spread, over or under, and whether it's going our way
        kind = "sp" if not is_total(p) else ("ov" if p["pick"] == "Over" else "un")
        side = "up" if m > 0 else ("dn" if m < 0 else "even")
        if halftime and abs(m) < 1: side = "even"   # within a point of pace = basically on it
        if halftime:
            pool = f"h_{kind}_{side}" if side != "even" else ("h_sp_even" if kind == "sp" else "h_tot_even")
            if side == "even": head = "right on pace"
            else: head = f"{'up' if m > 0 else 'down'} {tag(m)}"
            queue("half", f"half|{key}", f"<b>HALF: {label(p)}</b>\n{score}\n{where}{head} {say(pool)}")
        if period >= 2 and secs <= SWEAT_SECS and not halftime:
            close = abs(m) <= (SWEAT_TOTAL if is_total(p) else SWEAT_SPREAD)
            if close:
                if side == "even": pool = "s_sp_even" if kind == "sp" else ("s_ov_up" if kind == "ov" else "s_un_dn")
                else: pool = f"s_{kind}_{side}"
                head = "right on it" if side == "even" else f"{'up' if m > 0 else 'down'} {tag(m)}"
                queue("sweat", f"sweat|{key}|{period}", f"<b>SWEAT: {label(p)}</b>\n{st.get('displayClock')} left. {score}\n{where}{head} {say(pool)}")
    elif t["state"] == "post" and t.get("completed"):
        r = "W" if m > 0 else ("L" if m < 0 else "P")
        state.setdefault("results", {})[key] = r
        head = {"W": f"<b>CASHHH {label(p)}</b> ✅ {say('win')}", "L": f"<b>L {label(p)}</b> {say('loss')}", "P": f"<b>push {label(p)}</b> {say('push')}"}[r]
        queue("final", f"final|{key}", f"{head}\nfinal: {score}")

def recap(state, d, picks):
    res = state.get("results", {})
    keys = [f"{d}|{label(p)}" for p in picks]
    if not all(k in res for k in keys): return
    w = sum(res[k] == "W" for k in keys); l = sum(res[k] == "L" for k in keys); pu = len(keys) - w - l
    units = sum(payout(p["odds"], 1) if res[f"{d}|{label(p)}"] == "W" else (-1 if res[f"{d}|{label(p)}"] == "L" else 0) for p in picks)
    day = datetime.fromisoformat(d).strftime("%a %-m/%-d").upper()
    rec = f"{w}-{l}" + (f"-{pu}" if pu else "")
    vibe = say("recap_w") if units > 0 else (say("recap_l") if units < 0 else say("recap_even"))
    flush(state)   # finals go out before the recap
    once(state, f"recap|{d}", "\n".join([f"<b>{day} RECAP</b>", f"{rec}, {units:+.2f}u", "", vibe]))

def tomorrow_lines(state):
    """Heads-up when DraftKings has posted most of tomorrow's lines."""
    n = now()
    if not (n.hour >= 15 or n.hour < 5): return
    d = (n.date() + timedelta(days=1 if n.hour >= 15 else 0)).isoformat()
    ev = scoreboard(d)
    if not ev: return
    withodds = sum(1 for e in ev if e["competitions"][0].get("odds"))
    pct = withodds / len(ev)
    day = datetime.fromisoformat(d).strftime("%a %-m/%-d").upper()
    for th in (0.5, 0.9):
        if pct >= th:
            once(state, f"posted|{d}|{th}", f"<b>{day} lines are {int(th*100)}%+ up</b> ({withodds}/{len(ev)} games) {say('lines_up')}")

LOOP_SECS = 30          # how often to check while a game is live
LOOP_MAX_MIN = 330      # stay awake through the whole slate (GitHub allows 6h)

def run_once(state):
    """One pass over the cards. Returns True if any card game is live or tips within 90 min."""
    _sb.clear()
    hot = False
    try:
        cards = read_card()
    except Exception as ex:
        print("card read failed", ex); cards = {}
    today = now().date()
    for d in (today - timedelta(days=1), today, today + timedelta(days=1)):
        d = d.isoformat(); picks = cards.get(d, [])
        if not picks: continue
        if d >= today.isoformat(): card_posted(state, d, picks)
        for p in picks:
            try:
                e = find_game(p)
                if not e: print("no game match for", p["matchup"]); continue
                st = e["competitions"][0]["status"]["type"]["state"]
                if st == "in": hot = True
                elif st == "pre":
                    tip = datetime.fromisoformat(e["date"].replace("Z", "+00:00"))
                    if tip - now() < timedelta(minutes=90): hot = True
                line_moves(state, p, e)
                live(state, p, e)
            except Exception as ex:
                print("error on", p["matchup"], ex)
        recap(state, d, picks)
    flush(state)
    try: tomorrow_lines(state)
    except Exception as ex: print("tomorrow lines failed", ex)
    # keep state small: forget anything older than 5 days
    cutoff = (today - timedelta(days=5)).isoformat()
    state["sent"] = {k: v for k, v in state.get("sent", {}).items() if k.split("|")[1] >= cutoff}
    for k in ("lines", "results"):
        state[k] = {kk: v for kk, v in state.get(k, {}).items() if kk.split("|")[0] >= cutoff}
    save_state(state)
    return hot

def main():
    """Run once; while any of our games is live, keep checking every 30s so sweat alerts are on time."""
    import time
    state = load_state()
    start = time.time()
    while run_once(state) and time.time() - start < LOOP_MAX_MIN * 60:
        time.sleep(LOOP_SECS)

if __name__ == "__main__":
    main()
