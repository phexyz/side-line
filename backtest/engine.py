"""Event-driven backtester for the in-arena "tap on a basket" Kalshi strategy.

Everything is grounded in the public Kalshi fill tape (no historical order book exists) and the ESPN
play-by-play. One simulated trade per scoring play:

  t0        ESPN `wallclock` of the scoring play (1 s resolution, lags the real event)
  t_event   = t0 - STAMP_LAG          the moment the fan in the arena sees the ball go in
            (anchor="mkt": t_event = first real market reaction - REACT instead; sensitivity only)
  t_arr     = t_event + LATENCY       the order reaches Kalshi's matching engine

Decision (only information available at t_arr):
  - which team scored and how many points (the button the fan pressed)
  - Kalshi tape up to t_event (pre-event ask/bid/mid), and up to t_arr for the "already moved" filter
  - scoreboard state before the play (margin, period, clock)
  - fair-value jump estimate E: "espn" = ESPN win-prob change of the play (ESPN's model applied to the
    known post-play state), or "bm" = Brownian-motion win model anchored on the Kalshi pre-event mid:
        z = Phi^-1(mid_pre);  z' = z + pts_eff / (SIGMA * sqrt(minutes_left));  E = Phi(z') - Phi(z)
    pts_eff (per 1/2/3 points) is fit to ESPN dWP on the tuning game only (fit_bm()), never to Kalshi.

Entry (taker sweep with a limit):
  limit = floor_cent(ask_pre + chase * E). Resting liquidity is unobservable, so same-direction taker
  fills that happened AFTER t_arr (within `window` s and before the next play's event) at buy-price <=
  limit are treated as asks that would have filled us instead (cheapest first), times `share`.
  Optional `rest=True`: the unfilled remainder rests as a bid at `limit`; opposite-direction taker
  fills (slow sellers) at <= limit in the window fill it at `limit` (maker fee).

Exit:
  taker H : sell at the bid prevailing at t_arr + H (median of seller-initiated fills in +-2 s, else
            median fill - 1c, else last fill - 1c), taker fee, -1c on the part of the size above the
            bid-side volume seen in [t-5, t+10].
  maker   : post an ask at ceil_cent(entry_vwap) + target right after entry; filled by later
            same-direction taker fills NOT already used for our entry: fully when they trade through
            (price > ask), 50% of their size when they print at the ask (queue); maker fee on fills;
            leftover is taker-exited at t_arr + H.
  hold    : never exit by trading. Kalshi keeps one net position per market (YES and NO offset), so the
            next opposite-direction tap closes it with no extra fee, and the remainder settles. Expected
            value = post-event fair price: marked at the mid (median seller & buyer fill in +-5 s) at
            t_arr + H. No exit fee, no spread paid.
  maker_hold: maker exit as above, leftover held (marked like `hold`) instead of taker-exited.
  settle  : hold to the game result (realized; reported separately -- one coin flip per game).

Fees (series KXNBAGAME reports fee_type="quadratic_with_maker_fees", fee_multiplier=1):
  taker = ceil_cent(0.07 * C * P * (1-P)), maker = ceil_cent(0.0175 * C * P * (1-P)), rounded up per
  order (one order may sweep several price levels: rounding applied once to the order total).
"""
from __future__ import annotations

import bisect
import json
import math
import pathlib
import statistics
from dataclasses import dataclass, field
from datetime import datetime
from statistics import NormalDist

import numpy as np

ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
N01 = NormalDist()

TAKER_RATE = 0.07
MAKER_RATE = 0.0175
SIGMA = 1.85            # points of final-margin noise per sqrt(minute) (NBA ~12.5 pts SD over 48 min)
PTS_EFF_DEFAULT = {1: 0.30, 2: 1.00, 3: 2.00}   # replaced by fit_bm() on the tuning game


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def ceil_cent(x):
    return math.ceil(round(x * 100, 6)) / 100


def floor_cent(x):
    return math.floor(round(x * 100, 6)) / 100


def taker_fee(contracts_prices):
    """contracts_prices: iterable of (C, P) traded by ONE order. Rounded up to the cent once."""
    raw = sum(TAKER_RATE * c * p * (1 - p) for c, p in contracts_prices)
    return ceil_cent(raw) if raw > 0 else 0.0


def maker_fee(contracts_prices):
    raw = sum(MAKER_RATE * c * p * (1 - p) for c, p in contracts_prices)
    return ceil_cent(raw) if raw > 0 else 0.0


# ------------------------------------------------------------------------------------------ data
def _clock_s(s):
    if ":" in s:
        m, sec = s.split(":")
        return int(m) * 60 + float(sec)
    return float(s)


@dataclass
class Game:
    name: str
    home: str
    away: str
    home_won: bool
    plays: list            # scoring plays with features
    T: np.ndarray          # fill times (unix s, float)
    P: np.ndarray          # home-win price of each fill
    Q: np.ndarray          # contracts
    D: np.ndarray          # +1 taker bought home exposure, -1 taker bought away exposure
    extra: dict = field(default_factory=dict)


def load_kalshi_fills(d: pathlib.Path):
    f = d / "kalshi_trades.json"
    if f.exists():
        k = json.loads(f.read_text())
    else:   # fall back to whatever slices are cached (read-only; never fetches)
        k = {}
        for c in sorted((d / "kalshi_cache").glob("*.json")):
            tk = c.name.rsplit("_", 2)[0]
            k.setdefault(tk, {})
            for t in json.loads(c.read_text()):
                k[tk][t["trade_id"]] = t
        k = {tk: list(v.values()) for tk, v in k.items()}
    rows = []
    for tk, trades in k.items():
        event, side = tk.rsplit("-", 1)
        is_home = event.endswith(side)          # event code ends ...AWAYHOME
        for t in trades:
            y = float(t["yes_price_dollars"])
            px = y if is_home else 1 - y
            dd = (1 if t["taker_side"] == "yes" else -1) * (1 if is_home else -1)
            rows.append((ts(t["created_time"]), px, float(t["count_fp"]), dd))
    rows.sort()
    a = np.array(rows, dtype=float)
    return a[:, 0], a[:, 1], a[:, 2], a[:, 3].astype(int)


def load_game(name: str) -> Game:
    d = DATA / name
    e = json.loads((d / "espn.json").read_text())
    comps = e["header"]["competitions"][0]["competitors"]
    home = next(c for c in comps if c["homeAway"] == "home")
    away = next(c for c in comps if c["homeAway"] == "away")
    home_id = home["team"]["id"]
    home_won = bool(home.get("winner"))
    wp = {w["playId"]: w["homeWinPercentage"] for w in e.get("winprobability", [])}
    plays, prev_wp = [], None
    for p in e["plays"]:
        cur = wp.get(p["id"], prev_wp)
        if p.get("scoringPlay") and p.get("wallclock") and p.get("team"):
            per = p["period"]["number"]
            clk = _clock_s(p["clock"]["displayValue"])
            sec_left = (4 - per) * 720 + clk if per <= 4 else clk
            s = 1 if p["team"]["id"] == home_id else -1
            pts = int(p.get("scoreValue", 0))
            hs, as_ = p["homeScore"], p["awayScore"]
            hs0, as0 = (hs - pts, as_) if s == 1 else (hs, as_ - pts)
            ttxt = p.get("type", {}).get("text", "").lower()
            plays.append({
                "id": p["id"], "t0": ts(p["wallclock"]), "period": per, "clock": p["clock"]["displayValue"],
                "sec_left": sec_left, "s": s, "pts": pts, "is_ft": "free throw" in ttxt or pts == 1,
                "home_margin0": hs0 - as0, "margin0": s * (hs0 - as0),
                "wp_pre": prev_wp, "dwp": (s * (cur - prev_wp)) if (cur is not None and prev_wp is not None) else None,
                "text": p["text"].replace("\n", " "), "score_after": f"{as_}-{hs}",
                "scorer_won": (s == 1) == home_won,
            })
        prev_wp = cur
    plays.sort(key=lambda x: x["t0"])
    T, P, Q, D = load_kalshi_fills(d)
    return Game(name, home["team"]["abbreviation"], away["team"]["abbreviation"], home_won, plays, T, P, Q, D)


# ------------------------------------------------------------------------------------------ fair value
def bm_jump(mid_home, home_margin0, sec_left, s, pts, pts_eff=None):
    """Expected move (scorer-side price units) of a score, Brownian-motion model anchored on the market."""
    pe = (pts_eff or PTS_EFF_DEFAULT).get(pts, pts)
    tau = max(sec_left / 60.0, 0.25)
    p = min(max(mid_home, 0.01), 0.99)
    z = N01.inv_cdf(p)
    z2 = z + s * pe / (SIGMA * math.sqrt(tau))
    return s * (N01.cdf(z2) - p)


def fit_bm(game: Game):
    """Least-squares pts_eff per point value so the BM jump matches ESPN dWP (ESPN model, not Kalshi)."""
    out = {}
    for pts in (1, 2, 3):
        rows = [p for p in game.plays if p["pts"] == pts and p["dwp"] is not None and p["wp_pre"] is not None
                and 0.03 < p["wp_pre"] < 0.97]
        best = None
        for pe in np.arange(0.05, 3.51, 0.05):
            err = sum((bm_jump(p["wp_pre"], p["home_margin0"], p["sec_left"], p["s"], pts, {pts: pe}) - p["dwp"]) ** 2
                      for p in rows)
            if best is None or err < best[0]:
                best = (err, round(float(pe), 2))
        out[pts] = best[1] if best else PTS_EFF_DEFAULT[pts]
    return out


# ------------------------------------------------------------------------------------------ simulation
@dataclass(frozen=True)
class Exec:
    stamp_lag: float = 2.75
    latency: float = 0.4
    model: str = "espn"        # espn | bm
    chase: float = 0.5
    share: float = 1.0
    window: float = 10.0       # seconds after arrival that taker fills count as our liquidity
    rest: bool = False         # rest the remainder as a bid at the limit
    cap: float = 1000.0        # $ per play ("liq" handled by caller via cap_override)
    anchor: str = "stamp"      # stamp | mkt
    react: float = 0.5         # anchor=mkt: fastest traders react this long after the event
    # REVIEW: strict=True makes the entry consistent with an IOC order. A post-arrival taker buy at price p
    # only counts as an ask that was resting when we arrived if no same-direction taker buy between our
    # arrival and that fill traded ABOVE p (a buy above p proves nothing was offered at <= p at that moment,
    # so the p ask was posted later and an IOC sent at t_arr could not have hit it).
    strict: bool = False


@dataclass(frozen=True)
class Exit:
    kind: str = "taker"        # taker | maker | maker_hold | hold | settle
    H: float = 10.0
    target: float = 0.02       # maker: $ above entry vwap; negative => fraction of E (e.g. -0.5 = half of E)


class Sim:
    """Precomputes per-direction buy-side price arrays and per-play context for one game."""

    def __init__(self, game: Game, pts_eff=None):
        self.g = game
        self.T = game.T
        self.BP = {1: game.P, -1: 1.0 - game.P}       # price paid to buy the scorer side
        self.D = game.D
        self.Q = game.Q
        self.pts_eff = pts_eff or PTS_EFF_DEFAULT
        self._ctx = {}

    # --- tape helpers
    def _i(self, t):
        return bisect.bisect_right(self.T, t)

    def _last(self, t, s, d=None, back=60.0):
        """last buy-side price (side s) of a fill at or before t (optionally taker direction d)."""
        i = self._i(t) - 1
        T, D, BP = self.T, self.D, self.BP[s]
        while i >= 0 and T[i] >= t - back:
            if d is None or D[i] == d:
                return BP[i]
            i -= 1
        return None

    def bid_at(self, t, s):
        """price at which we could sell side s at time t (exit evaluation only)."""
        lo, hi = self._i(t - 2.0 - 1e-9), self._i(t + 2.0)
        BP, D = self.BP[s], self.D
        sellers = [BP[j] for j in range(lo, hi) if D[j] == -s]
        if sellers:
            return statistics.median(sellers)
        if hi > lo:
            return statistics.median(BP[lo:hi]) - 0.01
        x = self._last(t, s, back=600)
        return None if x is None else x - 0.01

    def mid_at(self, t, s, half=5.0):
        """mark price (side s) at t: midpoint of median seller- and buyer-initiated fill prices in +-half s
        (exit evaluation only). Falls back to the median fill, then the last fill."""
        lo, hi = self._i(t - half - 1e-9), self._i(t + half)
        BP, D = self.BP[s], self.D
        b = [BP[j] for j in range(lo, hi) if D[j] == -s]
        a = [BP[j] for j in range(lo, hi) if D[j] == s]
        if a and b:
            return (statistics.median(a) + statistics.median(b)) / 2
        if hi > lo:
            return float(statistics.median(BP[lo:hi]))
        return self._last(t, s, back=600)

    def bid_volume(self, t, s):
        lo, hi = self._i(t - 5), self._i(t + 10)
        m = self.D[lo:hi] == -s
        return float(self.Q[lo:hi][m].sum())

    def first_reaction(self, pl, ask_ref, E):
        """anchor=mkt: first same-direction taker fill in [t0-6, t0+4] at >= ask_ref + max(1c, E/3)."""
        s = pl["s"]
        lo, hi = self._i(pl["t0"] - 6), self._i(pl["t0"] + 4)
        thr = ask_ref + max(0.01, E / 3) - 1e-9
        for j in range(lo, hi):
            if self.D[j] == s and self.BP[s][j] >= thr:
                return self.T[j]
        return None

    # --- per-play context for (stamp_lag, latency, model, anchor, react): pre prices, E, moved
    def context(self, k, ex: Exec):
        key = (k, ex.stamp_lag, ex.latency, ex.model, ex.anchor, ex.react)
        if key in self._ctx:
            return self._ctx[key]
        pl = self.g.plays[k]
        s = pl["s"]
        t_ev = pl["t0"] - ex.stamp_lag
        if ex.anchor == "mkt":
            a0 = self._last(pl["t0"] - 6, s, d=s)
            e0 = max(pl["dwp"] or 0.0, 0.0)
            tr = self.first_reaction(pl, a0, e0) if a0 is not None else None
            if tr is not None:
                t_ev = tr - ex.react
        ask = self._last(t_ev, s, d=s)
        bid = self._last(t_ev, s, d=-s)
        if ask is None and bid is None:
            ctx = None
        else:
            if ask is None:
                ask = bid + 0.01
            if bid is None:
                bid = ask - 0.01
            mid = (ask + bid) / 2
            mid_home = mid if s == 1 else 1 - mid
            if ex.model == "espn":
                E = max(pl["dwp"], 0.0) if pl["dwp"] is not None else None
            else:
                E = max(bm_jump(mid_home, pl["home_margin0"], pl["sec_left"], s, pl["pts"], self.pts_eff), 0.0)
            t_arr = t_ev + ex.latency
            ask_arr = self._last(t_arr, s, d=s, back=t_arr - t_ev + 1e-9)
            moved = (ask_arr - ask) if ask_arr is not None else 0.0
            ctx = {"t_ev": t_ev, "t_arr": t_arr, "ask_pre": ask, "bid_pre": bid, "mid_pre": mid,
                   "mid_home": mid_home, "E": E, "moved": moved}
        self._ctx[key] = ctx
        return ctx

    def next_event_time(self, k, ex: Exec):
        pls = self.g.plays
        t0 = pls[k]["t0"]
        for j in range(k + 1, len(pls)):
            if pls[j]["t0"] > t0 + 0.5:
                return pls[j]["t0"] - ex.stamp_lag
        return 1e18

    # --- entry
    def entry(self, k, ex: Exec, cap=None, max_window=None):
        ctx = self.context(k, ex)
        if ctx is None or ctx["E"] is None:
            return None
        # ESPN sometimes stamps an and-one FT (or a pair of FTs) with the same wallclock as the previous
        # score; its real time is unknown and it would re-use the same fills, so it is not traded.
        if k > 0 and self.g.plays[k]["t0"] - self.g.plays[k - 1]["t0"] < 0.5:
            return None
        s = self.g.plays[k]["s"]
        cap = ex.cap if cap is None else cap
        lim = min(floor_cent(ctx["ask_pre"] + ex.chase * ctx["E"]), 0.99)
        lim = max(lim, ctx["ask_pre"])
        t_arr = ctx["t_arr"]
        w = ex.window if max_window is None else min(ex.window, max_window)
        t_end = min(t_arr + w, self.next_event_time(k, ex))
        lo, hi = self._i(t_arr), self._i(t_end)
        BP, D, Q = self.BP[s], self.D, self.Q
        if ex.strict:
            cand, runmax = [], -1.0
            for j in range(lo, hi):
                if D[j] != s:
                    continue
                if BP[j] <= lim + 1e-9 and BP[j] >= runmax - 1e-9:
                    cand.append((BP[j], j))
                runmax = max(runmax, BP[j])
        else:
            cand = [(BP[j], j) for j in range(lo, hi) if D[j] == s and BP[j] <= lim + 1e-9]
        cand.sort()
        budget, fills, used = cap, [], set()
        for px, j in cand:
            if budget <= 1e-9:
                break
            q = min(Q[j] * ex.share, budget / px)
            if q <= 0:
                continue
            fills.append((q, px))
            used.add(j)
            budget -= q * px
        mk = []
        if ex.rest and budget > 1e-9:
            for j in range(lo, hi):
                if budget <= 1e-9:
                    break
                if D[j] == -s and BP[j] <= lim + 1e-9:
                    q = min(Q[j] * ex.share, budget / lim)
                    mk.append((q, lim))
                    budget -= q * lim
        C = sum(q for q, _ in fills) + sum(q for q, _ in mk)
        if C <= 1e-9:
            return {"C": 0.0, "cost": 0.0, "fee": 0.0, "vwap": None, "lim": lim, "used": used, "ctx": ctx, "t_arr": t_arr}
        cost = sum(q * p for q, p in fills) + sum(q * p for q, p in mk)
        fee = taker_fee(fills) + maker_fee(mk)
        return {"C": C, "cost": cost, "fee": fee, "vwap": cost / C, "lim": lim, "used": used, "ctx": ctx,
                "t_arr": t_arr}

    # --- exits
    def taker_exit(self, s, C, t):
        b = self.bid_at(t, s)
        if b is None:
            return None
        b = min(max(b, 0.0), 1.0)
        excess = max(0.0, C - self.bid_volume(t, s))
        proceeds = C * b - 0.01 * excess
        fee = taker_fee([(C, b)]) if 0 < b < 1 else 0.0
        return proceeds - fee

    def exit(self, k, en, xt: Exit):
        pl = self.g.plays[k]
        s, C = pl["s"], en["C"]
        if xt.kind == "settle":
            return C * (1.0 if pl["scorer_won"] else 0.0)
        if xt.kind == "taker":
            return self.taker_exit(s, C, en["t_arr"] + xt.H)
        if xt.kind == "hold":
            # hold & net: never pay an exit fee. Kalshi nets YES/NO in one market, so the position is closed
            # by later opposite-side entries or settles at expiry. Its expected value is the post-event fair
            # price, so mark at the mid at t_arr+H (the realized settlement is reported by kind="settle").
            m = self.mid_at(en["t_arr"] + xt.H, s)
            return None if m is None else C * m
        # maker / maker_hold
        tgt_add = xt.target if xt.target >= 0 else max(0.01, -xt.target * en["ctx"]["E"])
        ask = min(ceil_cent(en["vwap"] + tgt_add), 0.99)
        t_post = en["t_arr"] + 0.2
        lo, hi = self._i(t_post), self._i(en["t_arr"] + xt.H)
        BP, D, Q = self.BP[s], self.D, self.Q
        rem, filled = C, 0.0
        for j in range(lo, hi):
            if rem <= 1e-9:
                break
            if D[j] != s or j in en["used"]:
                continue
            if BP[j] > ask + 1e-9:
                q = min(rem, Q[j])
            elif abs(BP[j] - ask) < 1e-9:
                q = min(rem, 0.5 * Q[j])
            else:
                continue
            filled += q
            rem -= q
        proceeds = filled * ask - (maker_fee([(filled, ask)]) if filled > 0 else 0.0)
        if rem > 1e-9:
            if xt.kind == "maker_hold":
                m = self.mid_at(en["t_arr"] + xt.H, s)
                tx = None if m is None else rem * m
            else:
                tx = self.taker_exit(s, rem, en["t_arr"] + xt.H)
            if tx is None:
                return None
            proceeds += tx
        return proceeds

    # --- one play
    def trade(self, k, ex: Exec, xt: Exit, cap=None):
        mw = xt.H if xt.kind not in ("settle", "hold", "maker_hold") else None
        en = self.entry(k, ex, cap=cap, max_window=mw)
        if en is None:
            return None
        if en["C"] <= 0:
            return {"k": k, "C": 0.0, "cost": 0.0, "pnl": 0.0, "en": en}
        proceeds = self.exit(k, en, xt)
        if proceeds is None:
            return None
        pnl = proceeds - en["cost"] - en["fee"]
        return {"k": k, "C": en["C"], "cost": en["cost"], "pnl": pnl, "en": en}


# ------------------------------------------------------------------------------------------ filters
@dataclass(frozen=True)
class Filt:
    min_E: float = 0.0          # skip if expected move < min_E
    pts: str = "all"            # all | fg (2,3) | no1 (same as fg) | 3
    when: str = "all"           # all | q1-3 | not_last2 (skip final 2 min of 4th/OT) | last6
    margin: float = 99          # skip if |margin before| > margin
    K: float = 99.0             # skip if price already moved > K * E before arrival
    pmin: float = 0.05          # skip if pre price (scorer side) outside [pmin, 1-pmin]
    min_net: float = -9.0       # skip if E - taker fee - maker exit fee - 1c spread < min_net (per contract)


def exp_net(ctx):
    """expected net per contract at decision time: move - taker entry fee - maker exit fee - 1c spread."""
    p = ctx["ask_pre"]
    return ctx["E"] - (TAKER_RATE + MAKER_RATE) * p * (1 - p) - 0.01


def passes(pl, ctx, f: Filt):
    if ctx is None or ctx["E"] is None:
        return False
    if ctx["E"] < f.min_E:
        return False
    if f.min_net > -9 and exp_net(ctx) < f.min_net:
        return False
    if f.pts == "fg" and pl["pts"] < 2:
        return False
    if f.pts == "3" and pl["pts"] != 3:
        return False
    if f.when == "q1-3" and pl["period"] > 3:
        return False
    if f.when == "not_last2" and pl["period"] >= 4 and pl["sec_left"] <= 120:
        return False
    if f.when == "last6" and not (pl["period"] >= 4 and pl["sec_left"] <= 360):
        return False
    if abs(pl["margin0"]) > f.margin:
        return False
    if f.K < 90 and ctx["moved"] > f.K * max(ctx["E"], 1e-9):
        return False
    if not (f.pmin <= ctx["mid_pre"] <= 1 - f.pmin):
        return False
    return True


def quarter(pl):
    return min(pl["period"], 4)


def metrics(game: Game, trades):
    """trades: list of trade dicts (in play order). Returns summary dict."""
    tr = [t for t in trades if t and t["C"] > 0]
    pnl = [t["pnl"] for t in tr]
    cum, peak, mdd = 0.0, 0.0, 0.0
    for x in pnl:
        cum += x
        peak = max(peak, cum)
        mdd = max(mdd, peak - cum)
    byq = {q: 0.0 for q in (1, 2, 3, 4)}
    inv, max_inv = 0.0, 0.0
    for t in tr:
        byq[quarter(game.plays[t["k"]])] += t["pnl"]
        inv += game.plays[t["k"]]["s"] * t["C"]          # home-equivalent contracts (relevant for hold exits)
        max_inv = max(max_inv, abs(inv))
    cost = sum(t["cost"] for t in tr)
    fees = sum(t["en"]["fee"] for t in tr)
    return {"n": len(tr), "pnl": round(float(sum(pnl)), 2),
            "per_trade": round(float(sum(pnl)) / len(tr), 2) if tr else 0.0,
            "hit": round(sum(x > 0 for x in pnl) / len(tr), 3) if tr else 0.0, "mdd": round(mdd, 2),
            "deployed": round(cost, 0), "ret_on_deployed": round(float(sum(pnl)) / cost, 4) if cost else 0.0,
            "contracts": round(sum(t["C"] for t in tr), 0), "entry_fees": round(fees, 2),
            "max_abs_inventory": round(max_inv, 0), "end_inventory_home_eq": round(inv, 0),
            **{f"q{q}": round(v, 2) for q, v in byq.items()}}


def run(game: Game, sim: Sim, ex: Exec, xt: Exit, f: Filt, cap_rule=None, inv_cap=None):
    """Full backtest of one parameter set.
    cap_rule='liq': per-play cap = clip(0.5 * median $ that WOULD have filled on the previous 10 traded plays
                    when probed at $5k, 200, 5000) -- history only, no lookahead.
    inv_cap: max |net position| in contracts (home-equivalent); same-direction entries are shrunk to respect
             it, risk-reducing entries are always allowed (useful with hold exits)."""
    trades, hist, inv = [], [], 0.0
    for k, pl in enumerate(game.plays):
        ctx = sim.context(k, ex)
        if not passes(pl, ctx, f):
            continue
        cap = ex.cap
        if cap_rule == "liq":
            probe = sim.entry(k, Exec(**{**ex.__dict__, "cap": 5000.0}),
                              max_window=xt.H if xt.kind not in ("settle", "hold", "maker_hold") else None)
            cap = min(5000.0, max(200.0, 0.5 * statistics.median(hist[-10:]))) if hist else 1000.0
            if probe and probe["C"] > 0:
                hist.append(probe["cost"])   # appended AFTER computing this play's cap
        if inv_cap is not None:
            room = inv_cap - pl["s"] * inv            # contracts we may add in the scorer direction
            room = max(room, 0.0) if pl["s"] * inv >= 0 else inv_cap + abs(inv)
            cap = min(cap, room * max(ctx["ask_pre"], 0.01) + 1e-9)
        t = sim.trade(k, ex, xt, cap=cap)
        if t:
            trades.append(t)
            inv += pl["s"] * t["C"]
    return metrics(game, trades), trades
