# Closed-loop simulator (`sim/`)

The referee for every strategy change: **a simulated you → the strategy engine → a replay of the real
Kalshi fill tape**, with placebos that must lose money.

| file | role |
|---|---|
| `human.py` | Simulated fan. Event = ESPN stamp − 2.75 s (± jitter), plus reaction (lognormal) plus uplink (Wi-Fi / 5G / busy LTE / congested profiles with spikes). Human errors: misses, wrong points, wrong team, double taps, false makes with a delayed UNDO. Profiles: `optimized`, `baseline`, `congested`, `perfect`. |
| `exchange.py` | Stateful exchange built from the tape: IOC fills against fills proven to be resting, resting orders filled by later prints, each tape fill consumable once, a `share` of each lot (competition), and real KXNBAGAME taker/maker fees. Positions are kept in home-YES units, so YES/NO netting is automatic. `strict=True` is the review-driven conservative mode. |
| `runner.py` | Event loop. A guarded broker raises `LookaheadError` if a strategy reads the future tape, and ground truth is hidden from the engine. `STRICT` also bounds timing: the basket is never earlier than the first market evidence − 0.5 s. Reports expected value (fills marked to the mid 30 s later) and realized P&L. |
| `strategy_ref.py` | Reference strategy with the broker interface; `variants/` subclass it. |
| `evaluate.py` | Standard harness: train/valid games, placebos (wrong team, 10 s late, random early), human profiles, share sensitivity. Flags: `--strict`, `--profile-file`, `--share`. |
| `sweep.py` | Grid search. |
| `final_select.py` | Every candidate in default AND strict mode with placebos; writes `results/final_select.json`. |
| `calibrate_from_logs.py` | Turns a real relay session log into your measured lead and error rates, plus a fitted `HumanProfile`. |
| `variants/` | Everything the 3-round, multi-agent improvement loop tried. Verifier audits are in `variants/VERIFY_NOTES.md`. |

```bash
python -m sim.evaluate --strict                          # pessimistic world
python -m sim.evaluate --strategy sim.variants.r3_exit:ExitSel --params '{...}'
python -m sim.final_select                               # rank all candidates
python -m sim.calibrate_from_logs <relay.jsonl> <game> --write-profile me
python -m sim.evaluate --profile-file sim/profiles/me.json --strict   # YOUR go/no-go number
```

Acceptance rule used by the improvement loop: expected value on the worse of train/valid must improve
by more than $5, realized P&L must not collapse, every placebo EV must stay below 0, and an independent
verifier must re-run the variant at 12 seeds and audit the code for lookahead and overfitting.
