# Verification: sim.variants.r1_entry_rest:RestEntry
params {"chase":0.4,"min_edge":0.01,"rest_s":6,"rest_off":0.01,"rest_frac":1,"rest_min_over":0.02}

Full run with --seeds 12 (candidate vs champion RefStrategy {}):
- ev_train 260.8 / ev_valid 216.3 -> ev_robust 216.3 vs 123.1 (+93). The claimed 255.1 came from 6 seeds; valid falls to 216 at 12.
- realized robust 278.2 vs 51.9; p10 -430.9 vs -369.4; realized_sd 472.5 vs 298.9; max_pos 3040 vs 2320 (above inv_cap 2000)
- placebos EV: wrongteam -805.4, late10 -18.3, early30 -200.1 (all < 0). On fresh seeds 3-11: late10 -17.3 (champion +3.9), wrongteam -941.6, early30 -110.2
- profiles: perfect 703.6 > congested 569.1 > baseline 529.7. The champion shows the same baseline<congested inversion (213/174/130).
- share 0.25 -> 446.7, 1.0 -> 808.9 (champion 86.8 / 110.6)
- Same chase/min_edge with rest_s=0: ev_train 130.1, ev_valid 142.3. So the gain comes from the resting maker bid.
- EV by fill type at 12 seeds: maker buys (rest bid) +270 atl-bos, +327 dal-phx, +228 lal-sas, +184 mem-min, -13 nop-lac.
Code review: uses only press fields and quotes at t<=now. No play ids, no ground truth, no game constants.
The bid rests only after the IOC at limit L leaves budget unspent. At that point no asks <= L exist, so a bid at L-0.01 is a
legitimate resting order (IOC-then-post) and not a crossing order. Caveat: the gain depends on the exchange model's
resting-buy fill rule ("through" taker sells fill us in full at our price, up to share). max_pos can exceed inv_cap.
Verdict: VERIFIED.
