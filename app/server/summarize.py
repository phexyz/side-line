"""Post-game summary of a relay JSONL log.

    python -m app.server.summarize                 # latest log in app/logs
    python -m app.server.summarize path/to.jsonl --json
"""
from __future__ import annotations

import argparse
import collections
import json
import pathlib
import statistics
import sys

from .config import APP_DIR


def _pct(xs, q):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    return round(xs[min(len(xs) - 1, int(q * len(xs)))], 1)


def _stats(xs):
    xs = [x for x in xs if x is not None]
    if not xs:
        return {"n": 0}
    return {"n": len(xs), "med": round(statistics.median(xs), 1), "p95": _pct(xs, 0.95), "max": round(max(xs), 1)}


def latest_log(log_dir: pathlib.Path | None = None) -> pathlib.Path | None:
    d = pathlib.Path(log_dir or APP_DIR / "logs")
    logs = sorted(d.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    return logs[-1] if logs else None


def summarize(path: str | pathlib.Path) -> dict:
    recs = [json.loads(line) for line in pathlib.Path(path).read_text().splitlines() if line.strip()]
    session = next((r for r in recs if r["ev"] == "session"), {})
    decisions = [r for r in recs if r["ev"] == "decision"]
    presses = {r["play"]: r for r in recs if r["ev"] == "press"}
    acks = {r["play"]: r for r in recs if r["ev"] == "order_ack"}
    evals = {r["play"]: r["pnl"] for r in recs if r["ev"] == "play_eval"}
    fills = [r for r in recs if r["ev"] == "fill"]
    marks = [r for r in recs if r["ev"] == "mark"]
    # recompute ledger from fills (home-YES units)
    pos = cash = fees = 0.0
    by_kind = collections.defaultdict(lambda: {"qty": 0.0, "fees": 0.0, "n": 0})
    seen = set()
    for f in fills:
        if f["trade_id"] in seen:
            continue
        seen.add(f["trade_id"])
        d = f["side"] if f["action"] == "buy" else -f["side"]
        yes = f["price"] if f["side"] == 1 else 1 - f["price"]
        pos += d * f["qty"]
        cash -= d * f["qty"] * yes + f["fee"]
        fees += f["fee"]
        k = by_kind[f["kind"]]
        k["qty"] += f["qty"]
        k["fees"] += f["fee"]
        k["n"] += 1
    last_mid = next((r["mid"] for r in reversed(marks) if r.get("mid") is not None), None)
    mid = last_mid if last_mid is not None else 0.5
    reasons = collections.Counter(d["reason"] for d in decisions)
    plays = []
    for d in decisions:
        a = acks.get(d["play"], {})
        plays.append({"play": d["play"], "btn": d["btn"], "reason": d["reason"], "mid_pre": d.get("mid_pre"),
                      "limit": d.get("limit"), "fair": d.get("fair"), "move": d.get("move"), "count": d.get("count"),
                      "filled": a.get("filled"), "vwap": a.get("vwap"), "ack_ms": a.get("ack_ms"),
                      "tap_age_ms": presses.get(d["play"], {}).get("tap_age_ms"), "pnl_eval": evals.get(d["play"])})
    filled = [p for p in plays if p["filled"]]
    ev = [p["pnl_eval"] for p in filled if p["pnl_eval"] is not None]
    out = {
        "log": str(path), "mode": session.get("mode"), "session": session.get("session"),
        "presses": len(decisions), "reasons": dict(reasons),
        "entries_sent": len(acks), "entries_filled": len(filled),
        "contracts_bought": round(sum(p["filled"] or 0 for p in filled), 2),
        "fills_by_kind": {k: {kk: round(vv, 2) for kk, vv in v.items()} for k, v in by_kind.items()},
        "position": round(pos, 2), "cash": round(cash, 2), "fees": round(fees, 2), "mark_mid": mid,
        "pnl_marked": round(cash + pos * mid, 2),
        "pnl_if_home_wins": round(cash + pos, 2), "pnl_if_away_wins": round(cash, 2),
        "play_eval": {"n": len(ev), "sum": round(sum(ev), 2), "mean": round(sum(ev) / len(ev), 2) if ev else None,
                      "hit_rate": round(sum(1 for x in ev if x > 0) / len(ev), 3) if ev else None},
        "latency_ms": {"tap_to_server": _stats([presses[p].get("tap_age_ms") for p in presses]),
                       "order_ack": _stats([a.get("ack_ms") for a in acks.values()])},
        "trips": [r for r in recs if r["ev"] in ("trip", "kill")],
        "marks": len(marks), "plays": plays,
    }
    return out


def print_report(s: dict, out=sys.stdout):
    p = lambda *a: print(*a, file=out)  # noqa: E731
    p(f"log {s['log']}  mode={s['mode']}")
    p(f"presses {s['presses']}  sent {s['entries_sent']}  filled {s['entries_filled']}  contracts {s['contracts_bought']}")
    p(f"reasons {s['reasons']}")
    p(f"P&L marked ${s['pnl_marked']:,.2f} (mid {s['mark_mid']})  if home wins ${s['pnl_if_home_wins']:,.2f}  "
      f"if away wins ${s['pnl_if_away_wins']:,.2f}  fees ${s['fees']:,.2f}  open position {s['position']}")
    pe = s["play_eval"]
    p(f"per-play (marked {pe['n']} plays): sum ${pe['sum']}  mean ${pe['mean']}  hit {pe['hit_rate']}")
    p(f"latency tap->server {s['latency_ms']['tap_to_server']}  order ack {s['latency_ms']['order_ack']}")
    for t in s["trips"]:
        p(f"TRIP {t}")
    p("play btn    reason             mid   limit fair  count filled vwap   eval$")
    for r in s["plays"][-60:]:
        p(f"{r['play']:>4} {r['btn']:<6} {r['reason']:<18} {r['mid_pre'] or '':<5} {r['limit'] or '':<5} "
          f"{r['fair'] or '':<5} {r['count'] or '':<5} {r['filled'] or '':<6} {r['vwap'] or '':<6} {r['pnl_eval'] if r['pnl_eval'] is not None else ''}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("log", nargs="?", help="JSONL log (default: latest in app/logs)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    path = pathlib.Path(a.log) if a.log else latest_log()
    if not path or not path.exists():
        print("no log found", file=sys.stderr)
        return 1
    s = summarize(path)
    if a.json:
        print(json.dumps(s, indent=1, default=str))
    else:
        print_report(s)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
