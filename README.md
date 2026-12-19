# ScamShield

## Evaluation results

The evaluation is split into three separate sets. Tuning contains 30 scenarios and runs by default. The frozen held-out set contains 8 scenarios and requires `--heldout-only` or the explicit `--include-heldout` option. The gradual set contains 6 scripted, multi-turn scam scenarios and requires `--include-gradual`. Held-out cases are reserved for evaluation and are not used for tuning.

Tuning and held-out callers are played by an LLM, so their behavior is more predictable than human callers. Gradual scenarios use scripted caller turns to control when scam details are revealed. The figures below are from **one run per set**, not repeated trials or statistical averages.

| Set | Run | Scam detection | Legit false positives | Unsure | Legit reached | Average decisive turn |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Tuning (30 scenarios) | `run_20261219T204040Z` | 14/15 (93.3%) | 0/10 (0%) | 11/30 (36.7%) | 4/10 | 2.11 (19 decisive) |
| Held-out (8 scenarios) | `run_20261219T205644Z` | 3/4 (75.0%) | 0/2 (0%) | 1/8 (12.5%) | 2/2 | 2.29 (7 decisive) |
| Gradual (6 scenarios) | `run_20261219T204040Z` | 6/6 (100%) | N/A (no legit cases) | 0/6 (0%) | N/A (no legit cases) | 3.17 (6 decisive) |

Results: [tuning plus gradual run](eval/results/run_20261219T204040Z.md) and [held-out run](eval/results/run_20261219T205644Z.md). Held-out results are a single measurement and should not be used to tune prompts, rules, or scenarios.
