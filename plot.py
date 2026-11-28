"""Charts for the side-line event study. Run after analyze.py.

  analysis/incorporation.png  median share of the price move done vs seconds from official stamp
  analysis/example_play.png   every fill around one big scoring play
"""
import csv
import json
import pathlib
import sys
from datetime import datetime

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

GAME = next((a for a in sys.argv[1:] if not a.startswith("--")), None) or "lal-sas-2026-11-27"
D = pathlib.Path(__file__).parent / "data" / GAME
A = D / "analysis"
COL = {"polymarket": "#257de0", "kalshi": "#f47230"}   # categorical slots 1, 2
INK, INK2, GRID = "#191919", "#666666", "#e6e6e6"

plt.rcParams.update({"font.size": 10, "axes.edgecolor": INK2, "axes.labelcolor": INK2,
                     "xtick.color": INK2, "ytick.color": INK2, "axes.spines.top": False,
                     "axes.spines.right": False, "axes.grid": True, "grid.color": GRID,
                     "grid.linewidth": 0.8, "lines.linewidth": 2})


def incorporation():
    fig, ax = plt.subplots(figsize=(8, 4.5), dpi=160)
    for venue, c in COL.items():
        f = A / f"curve_{venue}_fine.csv"
        if not f.exists():
            f = A / f"curve_{venue}.csv"
        if not f.exists():
            continue
        rows = [r for r in csv.DictReader(f.open()) if r["median_frac_of_move"] and -30 <= float(r["offset_s"]) <= 30]
        x = [float(r["offset_s"]) for r in rows]
        y = [100 * float(r["median_frac_of_move"]) for r in rows]
        ax.plot(x, y, color=c, drawstyle="steps-post")
        ax.annotate(f"{venue.capitalize()} (n={rows[0]['n']})", (x[-1], y[-1]), xytext=(4, 0),
                    textcoords="offset points", color=INK, va="center", fontsize=9)
    ax.axvline(0, color=INK2, lw=1, ls="--")
    ax.text(0.5, 3, "official play-by-play\ntimestamp", color=INK2, fontsize=8, va="bottom")
    ax.set_xlim(-30, 38)
    ax.set_ylim(-5, 110)
    ax.set_xlabel("seconds relative to official score timestamp")
    ax.set_ylabel("% of eventual price move done (median)")
    ax.set_title("How fast the Spurs–Lakers moneyline priced in each score", color=INK, loc="left", fontsize=11)
    fig.tight_layout()
    fig.savefig(A / "incorporation.png")


def example(period=4, clock="7:03"):
    e = json.loads((D / "espn.json").read_text())
    pl = next(p for p in e["plays"] if p["period"]["number"] == period
              and p["clock"]["displayValue"] == clock and p.get("scoringPlay"))
    t0 = datetime.fromisoformat(pl["wallclock"].replace("Z", "+00:00")).timestamp()
    fig, ax = plt.subplots(figsize=(8, 4.5), dpi=160)
    series = {}
    p = json.loads((D / "poly_trades.json").read_text())["trades"]
    series["polymarket"] = [(t["timestamp"] - t0, t["price"] if t["outcome"] == "Spurs" else 1 - t["price"], t["size"])
                            for t in p if -30 <= t["timestamp"] - t0 <= 45]
    kf = D / "kalshi_trades.json"
    if kf.exists():
        k = json.loads(kf.read_text())
        rows = []
        for tk, ts in k.items():
            for t in ts:
                tt = datetime.fromisoformat(t["created_time"].replace("Z", "+00:00")).timestamp() - t0
                if -30 <= tt <= 45:
                    y = float(t["yes_price_dollars"])
                    rows.append((tt, y if tk.endswith("-SAS") else 1 - y, float(t["count_fp"])))
        series["kalshi"] = rows
    for venue, rows in series.items():
        if not rows:
            continue
        mx = max(r[2] for r in rows)
        ax.scatter([r[0] for r in rows], [100 * r[1] for r in rows],
                   s=[12 + 300 * (r[2] / mx) ** 0.5 for r in rows], color=COL[venue], alpha=0.55,
                   edgecolors="white", linewidths=0.6, label=venue.capitalize())
    ax.axvline(0, color=INK2, lw=1, ls="--")
    ax.set_xlabel("seconds relative to official timestamp")
    ax.set_ylabel("Spurs win price (¢)")
    ax.legend(frameon=False, loc="lower left", labelcolor=INK, markerscale=0.6)
    ax.set_title(f"Every fill around: {pl['text'][:48]} (Q{pl['period']['number']} {pl['clock']['displayValue']})\n"
                 "marker area ∝ fill size", color=INK, loc="left", fontsize=10)
    fig.tight_layout()
    fig.savefig(A / "example_play.png")


if __name__ == "__main__":
    incorporation()
    example()
    print("wrote", A / "incorporation.png", A / "example_play.png")
