# MCXBot — Automated Strategy Discovery + Synthesis Pipeline (portable spec)

BUILD: An automated strategy discovery + synthesis pipeline for the MCXBot
SHORT-TERM SWING trading bot (daily bars, holding ~2–10 trading days).

## HORIZON CONSTRAINT (enforce everywhere)
Only swing/positional strategies on DAILY bars, exits technical over days
(cap = `MAX_HOLDING_DAYS`, currently 10). REJECT intraday/scalping (no intraday
feed exists) and REJECT long-term/fundamental/buy-and-hold. Bake this filter
into BOTH the web-search queries AND the registration validator.

## MARKET ADAPTATION (this is MCX, not equities)
- **Universe:** 9 MCX commodity futures (GOLD, SILVER, CRUDEOIL, NATURALGAS,
  COPPER, ALUMINIUM, ZINC, LEAD, NICKEL) — long AND short.
- **Liquidity gate = futures contract machinery, NOT stock volume:** the
  small-trade rule (`PAPER_MAX_MARGIN_PER_POSITION` 35k ceiling, GOLD/SILVER
  exempt, COPPER/NICKEL auto-skip because 1 lot >> ceiling), whole-lot sizing,
  plus per-contract volume. A discovered spec inherits these — it cannot bypass
  the sizing/skip rules.
- **Indicator vocabulary (auto-derive the `entry_expr` whitelist from the
  `Snapshot` dataclass):** close/high/low, close_prev, rsi, macd/macd_signal/
  macd_hist/macd_hist_prev, macd_{bull,bear}_cross_{recent,today}, sma*, vol_ratio,
  mom_5d/mom_20d, cmf/cmf_prev, fvg_{bull,bear}_{top,bottom}, anchored_vwap(+_high),
  volume_poc, pivot/r1/r2/s1/s2, 52w high/low. NO other fields are referencable.
- **Target/stop economics:** reuse `derive_target_stop` + pivot ladder;
  respect `MIN_MOVE_PCT` (1%), `MAX_RISK_PCT` (3% clamp — leverage).

## DELTA vs. the equities spec (four MCX changes)
1. **DIRECTION is first-class.** A spec carries `direction: LONG|SHORT|BOTH`.
   For BOTH, the interpreter evaluates the mirrored expression (RSI→100−x,
   sign-flipped momentum/CMF, bull↔bear FVG/VWAP) — matching the bot's existing
   short mirroring.
2. **Liquidity gate redefined** for futures (see above).
3. **Throttle discovery + raise the bar.** Small universe (~7 tradeable) + low
   signal frequency (~2 paper trades/day) + 50-trade graduation means candidates
   accumulate significance slowly, and the book has a ~50-variant capital ceiling.
   So: cap NEW registrations/day (e.g. ≤2 web + ≤2 mixer), and only register
   specs that clear a HIGHER backtest bar than the built-in fleet default.
4. **Regime-robustness check in the gate.** The edge is 2023–26
   precious-metals-bull-heavy (2024 was negative). Reject a spec that only works
   in one sub-window — require the OOS profit factor to hold across ≥2
   non-overlapping periods, not just the full span.

## ARCHITECTURE — build in this order

### PHASE 1 — Strategy-as-data + safe evaluator (FOUNDATION, do first)
- Strategy = DATA (JSON): `entry_expr` (boolean), `direction`, target/stop rule,
  params, `horizon`, `source`, `rationale`.
- `entry_expr` may ONLY reference the auto-derived indicator whitelist above.
- Evaluate with a HAND-WRITTEN AST interpreter — NO eval()/exec(), no builtins,
  no attribute/subscript/lambda/comprehension; calls limited to min/max/abs.
  Validate up front (whitelist + type check); swallow runtime errors so a bad
  strategy never fires and never crashes a scan.
- Register as a new strategy TYPE ("EXPR") alongside the 8 hardcoded channels;
  it flows through the same fleet plumbing.

### PHASE 2 — Backtest gate (overfitting defense — critical)
- Wire the EXISTING walk-forward backtester (`mcxbot/backtest.py`) in as a
  MANDATORY gate. A spec goes live only if it clears an OUT-OF-SAMPLE / held-out
  bar (profit factor > 1.2 on validation data) AND the regime-robustness check
  (delta #4). Add the explicit train/validate split + acceptance gate — the
  walk-forward engine exists, the gate wiring is new.

### PHASE 3 — Web strategy discoverer (once/day, existing schedule)
- Search the open web for published SWING commodity/MCX strategies in TWO lanes:
  - **TOP/PROVEN** — timeless queries, established named setups.
  - **LATEST/EMERGING** — recency-filtered (past year/month, "2026 …"), blogs,
    SSRN/arXiv, journals.
- Every query carries the horizon + daily-bar + commodity filter.
- LLM TRANSLATES extracted entry/exit rules + params into a spec over the
  existing vocabulary. Track `source` (lane + domain) for source-quality learning.
- Two outcomes: (a) fully expressible → Phase 2 gate → register (subject to the
  daily throttle); (b) needs an indicator not computed (COT, term structure,
  seasonality, DXY correlation, inventory…) → emit a flagged "needs indicator X"
  report for HUMAN review; never auto-run.
- Expect many (b) flags — commodity content skews intraday/fundamental.

### PHASE 4 — Genetic mixer (once/day)
- Treat the fleet ledger as a gene pool ranked by historical fitness.
- CROSSOVER (combine winning conditions across variants/channels) + MUTATE
  (nudge thresholds, add/drop a condition) → offspring specs.
- Offspring go through the SAME Phase 2 gate; use a train/validate split to
  avoid data-snooping; obey the daily registration throttle.

## INTEGRATION
New specs enter the EXISTING self-evolving fleet — same paper-forward-test, same
trade-count retire (≥30 trades & <35% win) / graduate (≥50 trades & ≥55% win)
rules, same per-strategy capital caps (5–25%). Discovery/mixing only PROPOSES;
the live paper market is the real judge. Respect the ~50-variant capital ceiling.

## SAFETY (non-negotiable)
Never execute LLM-written code; expressions are DATA run through a whitelist-only
interpreter. Bound fleet size. Everything paper-traded — `PLACE_ORDER_ENABLED`
stays False; no real orders.

## SEQUENCING RECOMMENDATION
Ship Phase 1 + 2 first as a self-contained, fully-safe unit (expression engine +
gate — high value, no throughput problem). Only add Phase 3 + 4 once you have
observed how many candidates the small MCX fleet can actually absorb.
