#!/usr/bin/env python3
"""Measure round-trip latency from THIS machine to Kalshi's public REST hosts.

Run it on each candidate relay box (AWS us-east-2, us-east-1, Chicago VPS, ...) and
keep the region with the lowest *warm, uncached* median. No credentials are used;
only public GET endpoints are hit, a few per second, well under the read rate limit.

  python3 tools/latency_probe.py                    # default hosts, 30 samples each
  python3 tools/latency_probe.py -n 100 --hosts external-api.kalshi.com

What it reports per host:
  cold   : one fresh connection each (curl): DNS, TCP connect, TLS done, first byte
  warm   : one kept-alive connection, cache-busted query string so CloudFront must go to
           origin ("Miss from cloudfront"). This is the number that matters for the hot
           path (the relay keeps its connection warm).
  hit    : same connection, cacheable URL ("Hit from cloudfront") = RTT to the CDN edge.
           warm - hit ~= edge->origin round trip + origin processing.
  pop    : CloudFront edge (x-amz-cf-pop), e.g. ORD = Chicago, IAD = Virginia, CMH = Columbus.
"""
import argparse, random, shutil, statistics as st, subprocess, time

import requests

PATH_STATUS = "/trade-api/v2/exchange/status"


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))]


def cold(host, n):
    if not shutil.which("curl"):
        return None
    fmt = "%{http_code} %{time_namelookup} %{time_connect} %{time_appconnect} %{time_starttransfer}"
    rows = []
    for _ in range(n):
        url = f"https://{host}{PATH_STATUS}?cb={random.getrandbits(40)}"
        out = subprocess.run(["curl", "-s", "-o", "/dev/null", "-w", fmt, url],
                             capture_output=True, text=True, timeout=20).stdout.split()
        if len(out) == 5 and out[0] != "000":  # 000 = no HTTP response (blocked/DNS)
            rows.append([float(x) * 1000 for x in out[1:]])
        time.sleep(0.25)
    if not rows:
        return None
    return [st.median(c) for c in zip(*rows)]


def warm(host, n, bust):
    s = requests.Session()
    s.get(f"https://{host}{PATH_STATUS}", timeout=10)  # open + warm the connection
    ts, pop, cache = [], None, None
    for _ in range(n):
        q = f"?cb={random.getrandbits(40)}" if bust else ""
        t = time.perf_counter()
        r = s.get(f"https://{host}{PATH_STATUS}{q}", timeout=10)
        ts.append((time.perf_counter() - t) * 1000)
        pop, cache = r.headers.get("x-amz-cf-pop"), r.headers.get("x-cache")
        time.sleep(0.2)
    return ts, pop, cache


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-n", type=int, default=30)
    ap.add_argument("--hosts", nargs="+",
                    default=["api.elections.kalshi.com", "external-api.kalshi.com"])
    a = ap.parse_args()
    for h in a.hosts:
        print(f"== {h}")
        try:
            c = cold(h, min(a.n, 10))
            if c:
                print("  cold  dns %.1f  tcp %.1f  tls %.1f  ttfb %.1f ms (median)" % tuple(c))
            for label, bust in (("warm", True), ("hit ", False)):
                ts, pop, cache = warm(h, a.n, bust)
                print(f"  {label}  median {st.median(ts):.1f}  p10 {pct(ts, .1):.1f}  "
                      f"p90 {pct(ts, .9):.1f}  max {max(ts):.1f} ms   pop={pop} x-cache={cache}")
        except Exception as e:  # unreachable host, DNS block, etc.
            print("  error:", type(e).__name__, e)


if __name__ == "__main__":
    main()
