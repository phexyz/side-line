"""Placebo / false-tap test for the recommended parameters.

For every scoring play we create a phantom "tap" with the same team and points at t0 + OFFSET seconds,
keeping only phantoms with no real scoring play within +-GAP seconds. Run through the same engine.
  - If the backtest were finding money in noise, phantoms would also be profitable. They should lose
    roughly half-spread + taker fee per contract.
  - The loss per phantom is the cost of a WRONG tap (waved-off basket, mis-tap), used for the
    wrong-direction stress in README.

  python backtest/placebo.py      -> backtest/results/placebo.json
"""
import copy
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import engine as E  # noqa: E402

RES = pathlib.Path(__file__).resolve().parent / "results"
OFFSETS = (45.0, -45.0)
GAP = 20.0


def main():
    s = json.loads((RES / "summary.json").read_text())
    r = s["recommended"]
    pts_eff = {int(k): v for k, v in r["pts_eff"].items()}
    xt = E.Exit(r["exit_kind"], r["H"], r["target"])
    f = E.Filt(**r["filter"])
    out = {}
    for name in s["games"]:
        g = E.load_game(name)
        real = [p["t0"] for p in g.plays]
        for off in OFFSETS:
            ph = []
            for p in g.plays:
                t = p["t0"] + off
                if min(abs(t - x) for x in real) > GAP:
                    q = copy.deepcopy(p)
                    q["t0"] = t
                    ph.append(q)
            ph.sort(key=lambda x: x["t0"])
            g2 = copy.copy(g)
            g2.plays = ph
            sim = E.Sim(g2, pts_eff)
            for lat in (0.2, 0.6):
                ex = E.Exec(stamp_lag=2.75, latency=lat, model="bm", chase=r["chase"], share=0.5, window=5.0,
                            cap=r["cap_usd"])
                m, trades = E.run(g2, sim, ex, xt, f, inv_cap=r.get("inv_cap_contracts"))
                C = sum(t["C"] for t in trades if t["C"] > 0)
                out[f"{name}|off{off:+g}|lat{lat}"] = {
                    "phantoms": len(ph), "trades": m["n"], "pnl": m["pnl"], "per_trade": m["per_trade"],
                    "per_contract_c": round(100 * m["pnl"] / C, 2) if C else None, "contracts": round(C)}
    tot_pnl = sum(v["pnl"] for v in out.values())
    tot_n = sum(v["trades"] for v in out.values())
    tot_c = sum(v["contracts"] for v in out.values())
    summ = {"total_pnl": round(tot_pnl, 1), "trades": tot_n, "per_trade": round(tot_pnl / max(tot_n, 1), 2),
            "per_contract_c": round(100 * tot_pnl / max(tot_c, 1), 2), "detail": out}
    (RES / "placebo.json").write_text(json.dumps(summ, indent=1))
    print(json.dumps({k: v for k, v in summ.items() if k != "detail"}, indent=1))


if __name__ == "__main__":
    main()
