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

# Verification: sim.variants.r2_select:SelectRest
params {"chase":0.4,"min_edge":0.01,"rest_s":6,"rest_off":0.01,"rest_frac":1,"rest_min_over":0.02,"end_s":24,"undo_mode":"last","q4_cap":6000,"q4_usd":3000,"q4_exp":8000}
Run against the working-tree r2_select.py (md5 4dccc906..., this differs from the copy in the WIP commit).

Full run with --seeds 12, candidate vs champion RestEntry. The claimed numbers reproduce exactly.
- ev_train 434.6 / ev_valid 280.0 -> ev_robust 280.0 vs 216.3 (+63.7). Realized robust 330.7 vs 278.2. p10 -473.9 vs -430.9.
  realized_sd 644 vs 472. max_pos 2840 vs 3040.
- Harness placebo EVs: wrongteam -898.4, late10 -53.8, early30 -55.7 (all < 0).
- Profiles: perfect 983.5, congested 818.8, baseline 783.5. The champion has the same baseline<congested inversion.
- Share sensitivity: 0.25 gives 561, 1.0 gives 1394.
Independent checks:
- Fresh seeds 12-23: ev_robust 232.0 vs 156.8. Strict mode, seeds 0-11: ev_robust 146.1 vs 78.5.
- Placebos on seeds 3-14: late10 -54.3, early30 +12.9 (positive), wrongteam -1069.
  Placebos on seeds 15-38: late10 -62.4, early30 -32.7. Champion on the same seeds: late10 -25.5, early30 -124.8.
- Profiles on seeds 3-8 (realized): perfect 990 > baseline 931 > congested 795.
- Ablations (12 seeds, ev_train/ev_valid):
  dead_only 280.8/237.4. undo_only 286.0/241.4. q4_only 342.4/80.3 (wrecks valid). dead+q4 416.6/245.8.
  dead+undo 306.0/261.4.
- EV by fill type per game: maker buys +266 vs +199, taker IOC buys +129 vs +94. market_sell -1.3 vs -23.0, so the variant relies less on the always-completes artifact.
Caveats:
- The late10 placebo passes only because of the Q4 sizing. Without it (dead+undo) late10 is +38 on harness seeds and +18 on seeds 15-38.
  The candidate's negative late10 comes mostly from lal-sas (-436); atl-bos, nop-lac and mem-min are positive.
  The sizing hides a late-press-profitable component instead of removing it.
- Q4 sizing is fragile: on its own it drops ev_valid to 80. It adds value only together with the dead-game filter.
- early30 is sign-unstable across seed sets (+12.9 on seeds 3-14).
Code review: the variant uses only press fields (score before, period, clock, team, points), quotes at t<=now and its own orders.
It uses no play ids, no ground truth, no game constants and no future reads. Resting prices are unchanged from the champion
(limit - 0.01). The end_s=24 and Q4 knobs are generic.
Verdict: VERIFIED (+63.7 ev_robust, placebos negative on harness seeds), with the caveats above. Watch late10/early30 on new games.

# Verification: sim.variants.r3_select:SelectR3
params = champion + "cls_over":[[{"pmin_period":4,"pm_lag":5,"max_premove":0.3},{"rest_min_over":0.01}]]
Run against the working-tree r3_select.py (md5 9909df5f...; the bc00933 copy is a WIP version).

Full run, --seeds 12, against champion r2_select SelectRest. Both reproduce the claimed numbers exactly.
- ev_train 469.9 / ev_valid 348.6 -> ev_robust 348.6 vs 280.0 (+68.6). Realized robust 708.2 vs 330.7.
  p10 +170.3 vs -473.9. realized_sd 548 vs 644. max_pos 3306 vs 2840.
- Harness placebo EVs: wrongteam -1236.6, late10 -51.4, early30 -30.4 (all < 0). Champion: -898 / -53.8 / -55.7.
- Profiles (realized, seeds 0-2): perfect 1261, congested 1202, baseline 925. The champion has the same baseline<congested inversion.
- Share sensitivity: 0.25 gives 672, 1.0 gives 1791.
Independent checks (scratch script calling sim.runner.evaluate):
- Fresh seeds 12-23: ev 440.2/304.9 -> robust 304.9 vs champion 411.5/232.0 -> 232.0 (+72.9).
- Placebo EV on seeds 3-26 (24 seeds), candidate vs champion: late10 -63.4 vs -58.9, early30 -8.1 vs -9.4,
  wrongteam -1409 vs -1012. All negative. early30 stays close to zero, as it does for the champion.
- Profiles on seeds 3-14, EV (realized): perfect 435.6 (1267) > baseline 385.1 (1122) > congested 295.7 (983).
  The ordering is correct here.
Code review: the mixin reads press fields (period, clock, score before, team, points), bx.quote(now), bx.quote(now - pm_lag)
and the model's expected move. All of these are available live. It does not read the future, ground truth, play ids or game constants.
The override is limited to the entry call. p and base are restored in a finally block. rest_min_over is read only in the entry gate,
so exits and timers are unchanged. The resting price is still floor(limit - 0.01) <= fair - fee - min_edge - 0.01, so no
absurd prices. The mid-30s mark is not touched, and it adds no market_sell use.
Caveats: realized gains are inflated by end-of-game marks on held late-favourite positions. The gain is concentrated in nop-lac EV
(177 -> 315). Strict mode adds little (152.7 vs 146.1, per claim; not re-run), so most of the gain depends on the default
resting-fill rule (a lot is consumed at a trade-at-price by queue share). early30 placebo is about zero on 24 seeds.
Verdict: VERIFIED (+68.6 ev_robust at 12 seeds, +72.9 on fresh seeds 12-23, placebos negative, profiles not badly inverted).
