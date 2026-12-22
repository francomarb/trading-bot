# PLAN.md — Trading Bot Roadmap

> Purpose: keep the active roadmap, live-readiness gates, and unresolved follow-ups
> easy to scan. Historical implementation detail belongs in git history and the
> focused docs under `docs/`.

---

## Current Operating State

The bot's next paper configuration has five active sleeves (credit spread is disabled):

| Sleeve | Strategy | Instruments | Status | Notes |
|---|---|---|---|---|
| Equity | SMA Crossover | Durable liquidity-ranked 100-name pool | Paper active | Trend-following; market entries; sector COLD warns |
| Equity | RSI Reversion | Static RSI watchlist | Paper active | RSI3 quick-exit reset; limit entries; stock SMA200/liquidity gates |
| Equity | Donchian Breakout | 100-name durable-liquidity pool | Paper active | Trend-continuation; TRENDING/RANGING/VOLATILE, BEAR blocked |
| Equity | Leveraged Trend | SPXL, TQQQ, TECL, SOXL | Paper active | Four slots; signal exits |
| Isolated options | SPY Options Reversion | SPY calls | Paper active | Single-leg options; lifecycle-UID ownership |
| Isolated options | Credit Spread | SPY + QQQ bull put spreads | Disabled | Historical evidence retained; no new entries |

Runtime posture:

- Launch method: local `tmux` via `./start_bot.sh` / `./recycle_bot.sh`
- Current execution mode: **not live**, paper validation continues
- Current live posture: strategies graduate individually from paper development; none is preselected for live use
- Before an actual live launch: at least one strategy must be operator-approved, slippage calibration must pass, the live-size throttle must be verified, and deployment hardening must be complete
- VPS work is intentionally deferred until the operator is satisfied that one or more strategies merit live consideration
- Current ownership model: `_positions: dict[position_id, Position]`
  - Equities use the ticker; single-leg options and spreads use durable UUID position IDs
  - The exact OCC contract is the option aggregation boundary; different contracts on one underlying can coexist, but exact-contract overlap is rejected
  - A single-leg strategy remains limited to one active position per underlying

Current allocation model:

| Pool | Share of deployable capital | Sleeves |
|---|---:|---|
| `equity` | 85% | SMA 25%, RSI 20%, Donchian 15%, Leveraged Trend 25% |
| `isolated_options` | 15% | SPY Options 15%; Credit Spread 0% while disabled |

This reallocation is a new SPY-options configuration cohort, not evidence that
the strategy is profitable or ready for live capital. Re-enable credit spread
only after checking broker positions and open MLEG orders.

The 2026-12-05 configuration moves five percentage points of deployable
capital from SMA to RSI. After restart, track new entries under the resulting
configuration hashes separately from earlier paper cohorts.

---

## Live Readiness Gates

Paper evidence is assessed per strategy. One strategy's weak or incomplete evidence
does not block another strategy from graduating, and meeting the criteria makes a
strategy eligible for operator review rather than automatically authorizing it for live use.

### Strategy Graduation Criteria

A strategy may be considered for live inclusion only when:

- It has a meaningful paper sample for its trading frequency, including completed entries and exits over enough time to avoid judging a short favorable streak.
- Net results and expectancy remain positive after realistic fees and slippage across meaningful subperiods, and profitability is not dominated by one exceptional winner.
- Drawdown, loss streaks, and capital usage stay within the strategy's documented risk limits.
- Evidence covers more than one market condition where practical, or clearly states which conditions remain untested.
- Entries, exits, protective orders, attribution, accounting, restart recovery, and operator controls work reliably for that strategy's instruments.
- The operator reviews the evidence and explicitly approves inclusion. Graduation is a decision, not an automatic threshold crossing.

Strategies that have not graduated remain in paper development and continue collecting
evidence or receiving reviewed improvements; they do not prevent an approved strategy
from proceeding.

| Gate | Status | Action |
|---|---|---|
| Per-strategy paper graduation | 🔄 In progress | Collect and review each strategy's evidence against the graduation criteria above. No strategy is preselected, and the portfolio does not require every strategy to pass together. |
| Slippage calibration (`10.D1`) | ✅ Initial paper checkpoint complete | Fourteen clean contract-v2 arrival-midpoint MARKET fills average 4.56 bps adverse slippage, so the 5 bps modeled allowance remains reasonable. All 14 are SELL exits; preserve the tail, continue passive collection, and do not treat this narrow sample as universal execution coverage. |
| Slippage drift enabled (`10.D2`) | ⏸ Deliberately disabled in paper | Keep `SLIPPAGE_DRIFT_ENABLED=False` during paper development. Revalidate a broader, then-current fill sample and enable the guard only as part of an explicitly approved live preflight; calibration completion does not authorize a paper-mode kill switch. |
| Strategy Health threshold watch (`11.10h`) | ✅ Closed — no tuning | The watch produced no false alarms and no defensible threshold change. Continue routine scheduled reports. |
| RSI3 simplification paper-watch (`11.23`) | 🔄 Current v1.1 cohort: 28 completed, 1 active | The exact-version cohort is 15 wins / 13 losses and about -$639 after modeled costs (profit factor 0.62). Audit winners versus losers by regime; do not change thresholds without a repeated, explainable distinction. |
| Credit-spread paper-watch (`11.30`, `11.34`, `11.41`) | ✅ Closed — operation proven, profitability weak | Entry and exit mechanics work. Further optimization waits for `11.63` bounded-entry-walk evidence. |
| SPY option trailing durability | ✅ Closed — incident not reproduced after hardening | The temporary diagnostic was retired 2026-09-04 after capturing 23 replacement decisions/results, 22 matching stream replacement events, two stop-fill contexts, and no diagnostic failure records. Reopen only on a new incident. |
| Capped equity entry stop durability | ✅ Closed — shared cancel/confirm/rebuild path validated naturally | MRNA on 2026-11-17 and MSFT/PLTR on 2026-11-18 each canceled an attached GTC child and immediately established one fill-reanchored standalone GTC stop, with no overlap or material unprotected interval. These events exercised the same hardened broker cancellation primitive used for DAY-child rebuilds. No Donchian DAY child has naturally exercised the post-PR #191 code yet; a focused regression test now isolates an exact-reference capped fill and proves durability alone rebuilds the DAY child as standalone GTC. Reopen only on a new incident; detailed history remains in `docs/deferred_followups.md`. |
| Single-leg exit fill durability | ✅ Reconfirmed end to end | Post-PR #61 substrate exit rows now include filled SMA, RSI, and SPY-options closes. The former “awaiting a signal-driven close” note is obsolete. |
| Live launch throttle (`10.G2`) | ⬜ Set at live flip | The flat `HARD_DOLLAR_LOSS_CAP` was retired 2026-09-01 (tripped on ordinary market noise once the account grew; did not scale). Account drawdown is owned by `MAX_DAILY_LOSS_PCT` (5%, scales); the launch-only "start tiny" gate is now `LIVE_SIZE_MULTIPLIER` ≤ 0.25, verified by preflight. |
| Preflight + dry run (`10.G5`) | ✅ Code complete | Re-run immediately before live flip |
| VPS deployment (`10.H1-H5`) | ⏸ Deferred by operator | Resume only after the operator is satisfied that at least one strategy merits live consideration. Then provision the production runtime, systemd, secure env, and log shipping. |
| Strategy graduation evidence package | 🔄 Versioned cohorts collecting; schema v4 separates canceled attempts from active exposure, treats immutable historical mark gaps as disclosed coverage rather than a permanent integrity failure, and requires a reviewed compatibility manifest for cross-hash pooling | Keep collecting before setting numeric mark-coverage/sample sufficiency thresholds. Preflight binding remains later work. |

---

## Active Work Queue

### Current Priority View — 2026-11-27

| Priority | Item | Current State | Next Action |
|---:|---|---|---|
| 1 | RSI v1.1 outcome audit (`11.23`) | 28 completed: 15 wins / 13 losses, but net expectancy remains negative and most evidence is RANGING | Assess which regimes show an edge first, then study which entry characteristics identify stronger candidates within each of those regimes |
| 2 | `11.61a` entry-candidate observation | The 17 older RSI v1.1 simulations were corrected; RANGING RSI now resolves 10/10 selected and 19/19 refused candidates | Continue collecting separate strategy/regime groups. Four RSI contention groups do not justify a ranking change |
| 3 | Strategy graduation evidence | Current exact-version evidence remains insufficient or unfavorable. The operator considers Leveraged Trend's initial cold-start losses expected and requests no further work on them now | Continue regime-specific paper collection; judge Leveraged Trend entry selection only after fresh signal-driven cycles |
| 4 | `11.60` / `11.62` heat limits | The historical watch still has only two would-block cases; 25 newer durable Donchian candidate observations were all below the proposed cap | Keep observing. There is no basis to enforce a strategy or portfolio heat ceiling yet |
| 5 | `11.63` credit-spread bounded entry walk | Paused at ten attempts (two fills, eight cancels) because credit spread is disabled | No further collection or tuning unless the operator deliberately re-enables the strategy |
| 6 | MLEG walk cancel acknowledgement | **Deferred, very low priority.** The shared MLEG workers would benefit any future spread strategy, but credit spread is the only current consumer and may be disabled for weak profitability and high complexity | Reopen before retaining, expanding, or adding an MLEG strategy; then require terminal canceled/fill/reject truth before another rung |

Evidence snapshot as of the **2026-11-25 close**: slippage has **14 qualifying SELL exits / 4.56 bps average adverse**, still too narrow to enable the paper drift guard. RSI v1.1 has **28 completed, 15 wins / 13 losses, about -$639 after modeled costs, with 1 active**; RANGING remains 10/22 and about -$780, while VOLATILE is 4/5 and about +$93 (too few for a regime conclusion). Donchian heat still has **2 historical would-block events and 25 newer below-cap observations**. Donchian's `168b30ef66c4` cohort has **4 completed losses / about -$208 with 1 active**; its earlier `61b45d9939a5` cohort has **13 completed, 2 wins / about -$58 with 2 active**. SPY options has **13 completed / about -$2,183 after costs** under its former 5% allocation; the new 15% allocation is a separate cohort with no completed result yet. Leveraged trend's four initial cold-start positions closed for about **-$6,156**; the operator considers this expected and has deferred further work. Credit-spread collection is paused. On 2026-11-27, `11.61a` corrected the 17 older RSI v1.1 refused simulations; RANGING RSI now resolves **10/10 selected and 19/19 refused** candidates. No ranking rule or strategy graduation is authorized; VPS and live-flip tasks remain deferred.

### P0 — Live Blockers

| Item | Why It Matters | Acceptance |
|---|---|---|
| ~~Strategy exit ownership after same-cycle closes~~ | ✅ **FIXED IN PR #181.** A cycle-start broker snapshot can retain a position after its owner closes it; strategy position resolution now requires exact runtime ownership, and the final single-leg close boundary refuses missing or mismatched ownership. | Closed with successful-owner-close/stale-snapshot and unowned-entry regression coverage. Startup remains the sole legacy-assignment path. |
| ~~Equity cross-strategy lifecycle claim guard~~ | ✅ **MERGED IN PR #170 AND PAPER-EXERCISED.** Durable pending/error ownership blocks another strategy before submit; lifecycle lookup/initialization failures block new equities without disabling exits; configured-store UID creation failure refuses whole and fractional submissions; broker refusals alert instead of masquerading as pending. The post-PR #169/#170 restart entered NORMAL mode. | Closed. Pair-level `SYMBOL_CONFLICT` telemetry supports the shared-pool forward watch. |
| Slippage kill-switch calibration | Live trading must halt if execution quality drifts beyond modeled edge | Paper fill audit shows thresholds are reasonable; `SLIPPAGE_DRIFT_ENABLED=True` before live |
| Trustworthy strategy graduation report | Lifecycle-first reporting groups partial exits and MLEG legs into reconciled outcomes. Forward daily marks use durable realized P&L plus broker unrealized P&L; a versioned regulatory model estimates costs without double-counting fill slippage. Unknown, missing, and unmodelable values stay unavailable. Schema v4 separates canceled attempts, discloses immutable mark gaps without making one transient day a permanent integrity veto, and forbids implicit cross-hash pooling. | Keep collecting, then review numeric mark-coverage/sample sufficiency thresholds and bind explicit operator approvals to preflight in a separate PR. |
| VPS/systemd deployment | **Deferred until at least one strategy merits live consideration.** Local Mac + tmux remains the paper-development environment. | After the operator authorizes this work: VPS provisioned, secrets deployed safely, `systemd` restarts bot on crash/boot, logs are recoverable |
| Live `.env` launch throttle | Launch-only protection: start sizes small | `LIVE_SIZE_MULTIPLIER` ≤ 0.25 verified by preflight (replaced the retired `HARD_DOLLAR_LOSS_CAP`). Malfunction is caught by the broker-error-streak and slippage-drift kill switches, not a flat dollar floor. |
| ~~Operator controls Phase A + B + C (`docs/operator_controls_proposal.md`)~~ | ✅ **PAPER-VALIDATED 2026-09-02.** Pause/resume, cancel, full close, exact-share equity reduce, exact-contract single-leg option reduce, residual GTC protection, durable P&L, and restart recovery all passed. The full-close defect found during the drill was fixed in PR #137; its repaired row and both reductions restored exactly once after recycle with NORMAL startup. | Closed. Genuine unexpected-protection latch clearing remains unit-tested and should be exercised operationally only when a real latch occurs; do not manufacture unsafe broker state for evidence. |
| Order lifecycle foundation (`docs/order_lifecycle_state_machine.md`) | ✅ **Shipped and exercised.** Durable per-order state, submit-time writes, stream/cycle/startup reconciliation, and substrate-driven dispatch are active. Filled substrate exits now exist for SMA, RSI, SPY options, Donchian, and credit spreads. The CRM restart regression now preserves an absent-position lifecycle when its exact entry order remains broker-open beyond the pending grace window. | Foundation evidence is complete; track optional cleanup in its own follow-ups. |

### P1 — Paper-Watch And Calibration

| Item | Why It Matters | Acceptance |
|---|---|---|
| ~~`11.26` evidence-integrity corrections~~ | ✅ **FIXED in PR #146.** Terminal outcomes retain their broker status, cumulative partial fills are preserved, and lifecycle P&L refreshes after stop accounting with startup repair for stale parents. | Closed. Corrected evidence was used for the picker verdict below. |
| `11.26` follow-up — stop accounting and benchmark availability | Recovered equity entries refresh the running fill basis. The sleeve allocator uses committed stop-fill P&L once per broker order. Health reports withhold comparisons when benchmark coverage is incomplete. | Regression coverage verifies cumulative fills, duplicate stop replay across restart, missing benchmark data, and measured flat returns. |
| ~~Operator reduce degraded-accounting parity~~ | ✅ **FIXED in PR #141.** A filled reduction with missing durable realized P&L reports accounting failure without booking an in-memory estimate into the allocator. | Closed. Durable-write and missing-P&L parity tests pass; a lifecycle projection failure still permits allocator accounting when durable P&L exists. |
| ~~Operator command expiry margin~~ | ✅ **FIXED in PR #142.** Heartbeats keep their short freshness window; engine-thread commands get 15 minutes after submission to reach a safe cycle boundary. | Closed. Expiration is scoped to the caller's action lane and covered by timing tests. |
| Slippage model unification review (`10.D1` support) | ✅ **COMPLETE.** Execution quality, implementation shortfall, and stop-gap erosion have separate contracts. Versioning excludes incompatible arrival-midpoint history from every current consumer. | Phases 1, 2, and 4 shipped. **Phase 3 cleanup closed as unnecessary 2026-09-04:** only 3 legacy rows match its predicates, while all 17 unversioned arrival rows are already excluded from calibration, kill switch, health, P&L, dashboard statistics, and reconciliation. Preserve the raw audit history; do not mutate `trades.db`. See [`docs/slippage_unification_tracker.md`](docs/slippage_unification_tracker.md). |
| ~~`11.10h` Strategy Health paper-watch~~ | ✅ **CLOSED — no tuning.** The calendar gate and calibration dry run found no false alarms or defensible threshold change. | Keep routine reports; reopen only on a real false positive or a sufficiently sampled negative verdict. |
| `11.23` RSI3 simplification paper-watch | 🔄 **Current v1.1 cohort: 28 completed, 15 wins / 13 losses, about -$639 after modeled costs, with 1 active.** Profit factor is 0.62. By entry regime (wins/closes, gross P&L): RANGING 10/22, -$780. VOLATILE 4/5, +$93. BEAR 1/1, +$49. The VOLATILE and BEAR samples are preliminary. | First use same-configuration paper fills and net expectancy to assess which regimes are worth trading. Then compare decision-time traits of stronger candidates within each supported regime (`11.61`). Give actual paper outcomes the most weight and use backtests and simulated refusals to form hypotheses. |
| RSI 50-candidate static-pool refresh | ✅ **PROMOTED 2026-09-09; CORRECTED 2026-09-20; CLEANUP COMPLETE 2026-10-05.** The active list is exactly the ranked 50. BAC was removed after its temporary preservation position became flat and terminal, creating a new RSI configuration-hash boundary. | Continue routine evidence collection under the new hash. Future temporary members remain only until flat and terminal. |
| Donchian 100-candidate durable-pool refresh | ✅ **PROMOTED 2026-09-19; PRESERVATION CLEANUP COMPLETE 2026-10-26.** SPCX was removed after its lifecycle became flat and terminal. The ranked 100 and selector rule are unchanged; the exact configuration boundary is `61b45d9939a5` → `168b30ef66c4`. | Continue tracking contention, warmed cycle duration, candidate starvation, and conservative risk-target clips; do not tune ranking or risk from the same snapshot. See [`docs/donchian-watchlist-selection.md`](docs/donchian-watchlist-selection.md). |
| `11.72` Shared watchlist profitability parsing and solvency provenance | ✅ **COMPLETE.** The shared parser preserves exact `Net Income` precedence, adds the narrow `Net Income Common Stockholders` fallback and source provenance, and exposes explicit solvency reasons. RSI, Donchian, SMA, the standalone report, and the historical RSI builder now fail closed consistently. ISRG replaced LIN in the Donchian ranked 100; BRK.B replaced BAC in the RSI ranked 50 on the frozen promotion window. All temporary preservation memberships are now closed and removed. [Sanitized operational evidence](https://github.com/francomarb/trading-bot/pull/161#issuecomment-5753960144) | Continue quarterly/stability-triggered refreshes rather than one-scan churn. |
| ~~`11.73` Donchian parameter rebaseline on the durable pool~~ | ✅ **COMPLETE — retain 30/15 pending forward evidence; 30/10 leads future hypotheses.** Stitched held-out results were 20/10 +14.3% / 0.97 Sharpe, 30/10 +18.4% / 1.01, 30/15 +15.7% / 0.71, and 55/20 +15.5% / 0.93. The expanding selector chose 30/10 in all five folds. Criterion 5 was registered as "directionally favorable" without naming a metric: under the implemented return reading every challenger fails, while under a Sharpe reading 30/10 clears all five proposal criteria. The ambiguity cannot be resolved post-result. This is fixed-current-cohort robustness evidence, not authority over paper outcomes. See [`docs/donchian_parameter_rebaseline.md`](docs/donchian_parameter_rebaseline.md). | Keep 30/15 and collect the frozen universe's paper cohort. If later evidence authorizes a separately pre-registered experiment, close-based 30/10 is the leading candidate; do not reinterpret criterion 5 to change the current configuration. |
| `11.74` Donchian deployment validation | 🔄 **HISTORICAL COMPARISON COMPLETE; FORWARD GATE OPEN — plausible core signal, unproven deployment, strongly adverse initial regime.** Evidence defects are repaired and the corrected 100-name configuration is frozen. The 4R shared-capital comparison found classic 20/10 improved Sharpe/drawdown versus current close-based 30/15 on both the old 32 and durable 100, while classic 55/20 was stronger on aggregate return but more contributor-concentrated. These classic results are conditional on enforcing the 4R cap: production remains observation-only, and the cap refused thousands of classic candidates while never binding current 30/15 here. The 2026-09-28 SMA v3 promotion is an effective-conditions boundary despite no Donchian hash change: 97 ranked names are now shared and higher-priority Donchian entries can contend with SMA ownership. The hard eight-position count is an upper bound, not sleeve-dollar capacity; `SLEEVE_FULL` can bind first. See [`docs/donchian_deployment_validation.md`](docs/donchian_deployment_validation.md). | Keep production/paper at close-based 30/15. Continue exact-config paper evidence until at least 25 trusted exits **and** enough independent entry clusters resolve; segment pre/post-2026-09-28 conditions and monitor `SYMBOL_CONFLICT` by blocked/owner pair plus `SLEEVE_FULL`. Only then reconsider a separately pre-registered experiment—30/10 first based on current historical direction—or graduation review. A classic experiment would also require a separate heat-enforcement decision. |
| ~~`11.71` Runtime cache, startup hydration, and cycle-latency audit~~ | ✅ **FOCUSED IMPLEMENTATION AND INITIAL RUNTIME VALIDATION COMPLETE.** PR #175 bounded retries and requests, preserved ambiguous submissions, quarantined corrupt cache pairs, and added startup/cycle/request/order/position telemetry. The first 257-cycle post-deployment sample had no cycle above one minute (maximum about 52.5 seconds) and negligible start lag; a brief network-error burst recovered without a long cycle. Laptop sleep remains the explanation for historical coverage gaps. See `docs/runtime_cache_cycle_audit.md`. | Closed. Its recovered option-fill follow-up is also implemented below. Native batching, durable Yahoo prewarm, stream/SDK migration, scheduler changes, owned-position-first ordering, and asynchronous settlement remain event-gated. |
| ~~Recovered single-leg option-fill completeness~~ | ✅ **IMPLEMENTED.** A reconciled fill now runs the same lifecycle-exact option completion routine as a normal async fill, restoring exact basis, trailing state, strategy anchoring, lifecycle counting, and the execution alert. The durable trailing row prevents duplicate alerts/counts while cumulative fill updates can refresh quantity and average basis. | Closed after focused tests. This remains independent of broader event-gated `11.71` ideas. |
| ~~MLEG terminal/accounting race~~ | ✅ **FIXED 2026-10-18; AFFECTED HISTORY RECONCILED.** A QQQ close reached terminal broker/lifecycle state before the specialized spread drain, suppressing the real two-leg accounting and later producing synthetic zero-P&L rows. MLEG fills now deduplicate on an atomic two-leg trade-ledger receipt, recovered closes replay from any prior non-terminal status, external-close fallback runs after specialized drains, and entry fills use broker fill credit. The affected QQQ lifecycle now contains one canonical filled exit pair and the corrected -$243 lifecycle result. | Closed with live-race, full/partial duplicate-replay, fill-credit, restart-with-vanished-legs, recovered partial-close, cycle-order, and repaired-history evidence. |
| ~~`11.70` SMA crossover entry-quality audit~~ | ✅ **CLOSED — retain current behavior.** Review-hardened fixed SIP development/held-out comparison: structure stop and extension cap have negative paired-delta CIs; pullback spans zero and selects omitted outcomes worse than random at its skip rate. Four-stop clusters are common in control history. No bot change is authorized. See [`docs/sma_entry_quality_audit.md`](docs/sma_entry_quality_audit.md). | Reopen only after ≥30 additional current-configuration closed trades materially contradict the expected clustered-loss / rare-runner shape, or when a materially different entry proposal is pre-registered together with a point-in-time earnings and historical-universe fidelity plan. Do not tune more thresholds against this result. |
| `11.75` SMA durable-pool refresh and filter audit | ✅ **PROMOTED 2026-09-28; PRESERVATION CLEANUP COMPLETE 2026-10-26.** DOCN was removed after its lifecycle became flat and terminal. The ranked 100 and selector rule are unchanged; the exact configuration boundary is `9d03f1d0d22d` → `5796582157ba`. | Continue collecting exact-config outcomes plus pair-level ownership conflicts and `SLEEVE_FULL`; do not pool the pre/post-cleanup hashes implicitly. |
| ~~`11.26` SPY options picker audit~~ | ✅ **CLOSED — picker accepted; hard spread ceiling tightened to 6%.** The current-picker cohort produced 11/14 fills (78.6%); picked spreads were 0.55% p50 / 1.27% p95, no fill exceeded 5%, and worst adverse entry drift was 3.5 bps. Contracts stayed within 17–24 DTE and near the 0.5%-ITM target. | Keep the scoring weights and 180-second timeout unchanged. Strategy profitability remains a separate graduation decision. |
| ~~`11.30` Credit-spread paper-watch~~ | ✅ **CLOSED — mechanically operational, not profitable in the observed sample.** Fourteen completed cycles and at least 49 historical attempts satisfy the evidence gate. | Do not reopen broad tuning. Collect bounded-entry-walk evidence under `11.63` before considering another optimization. |
| ~~`11.34` Credit-spread exit paper-watch~~ | ✅ **CLOSED — exit reliability accepted.** Fourteen cycles closed successfully. Older typed reasons are unavailable after normal log rotation. | Keep the current exit behavior; do not fabricate missing reasons or duplicate them into `trades.reason`. |
| ~~`11.41` Credit-spread close execution tuning~~ | ✅ **CLOSED — current limit walk retained.** Every observed close resolved on a limit rung and no market fallback fired. | Reopen only on a concrete close failure or a market-fallback event. |
| `11.41a` Arrival-midpoint capture for MLEG market-fallback closes | ⏸ **0 market fallbacks observed.** There is no evidence set to analyze. | Decide separately whether to add best-effort, non-gating midpoint capture before the first event; do not pool future market fills with limit-fill calibration. |
| `11.63` Credit-spread entry bounded walk | ⏸ **Paused at 10 post-change attempts: 2 fills, 8 cancels.** Credit spread is disabled for weak profitability; the planned ~20-attempt review will not complete in this configuration. | Do not retune the credit floor from this sample. Reopen only if the operator re-enables the strategy. |
| ~~`11.46b` SPY options VIX-percentile gate~~ | ✅ **PAPER-VALIDATED.** Logs show 672 low-VIX TRENDING blocks, 6 elevated-VIX TRENDING allows, and 2 RANGING-path fills. The gate behaves as designed. | Keep the 0.60 threshold unchanged. Future outcome evidence belongs to strategy graduation; no separate gate work remains. |
| `11.46c` Credit-spread IV-Rank follow-up | **NOT YET COLLECTING IV-Rank evidence.** Candidate rows record VIX/VXN proxy levels, not historical IV Rank. | Low priority while entry fills and profitability remain weak. If promoted, add observation-only IV-Rank capture before considering a gate. |
| ~~`11.48` Allocator risk-target reconciliation~~ ✅ **VERIFIED 2026-08-28** | Per-strategy stop-risk targets now size normal equity entries; exposure caps only reduce quantity. | Five unclipped paper entries matched their targets within broker quantity granularity. PWR and KBE were valid sleeve-cap clips, and ARM was ordinary whole-share rounding followed by a favourable fill. Decision budget, approved risk, binding cap, and launch multiplier now persist through late fills. Fill-time risk is separate; no allocation-lottery or sleeve-starvation regression was found. |
| ~~`11.49` Stop-gap erosion reporting~~ | ✅ **SHIPPED IN PR #88.** Health reports and the dashboard show stop-gap dollars and bps separately from execution-quality slippage. | Closed; informational only, with no health threshold. |
| Dashboard information architecture | ✅ **PHASE 1 + OBSERVATORY SUB-NAVIGATION IMPLEMENTED.** The read-only dashboard has five task-focused pages. Market Observatory routes among Pre-Open, Trend & Regime, Sector Breadth, and Earnings Clusters, rendering only the selected tool so observational growth does not recreate a long page or trigger unrelated data loads. Page fragments refresh independently instead of rerunning the whole UI on one global timer. | Continue normal layout validation. Earnings-cluster collection remains separate contract-first work; no observation may influence a running strategy without a later reviewed design. See [`docs/dashboard_information_architecture.md`](docs/dashboard_information_architecture.md). |
| Pre-open market observations | ✅ **COLLECTOR AND READ-ONLY DASHBOARD IMPLEMENTED.** Frozen v0.2 uses delayed historical SIP as the sole primary source for the versioned SPY/QQQ/XLK/SOXX starter cohort. The symbol-agnostic collector/store and bounded composite hook are deployed. The first integrated production session (2026-11-04) finalized all 12 expected observations as complete/fresh SIP records with no retries or strategy effects; collection hooks took about 1.0–2.3 seconds when active. Market Observatory now projects the latest finalized revisions through a SQLite read-only connection, including coverage, gaps, freshness, feed, and separate checkpoint/availability/collection provenance. | Continue prospective collection and monitor coverage/failure behavior. No observation may influence a running strategy without a separate evidence-backed consumer design and review. See [`docs/preopen_observation_contract.md`](docs/preopen_observation_contract.md). |
| Earnings-cluster observations | 🔄 **LEDGER/COLLECTOR IMPLEMENTED; OPERATIONAL SETUP AND PRESENTATION PENDING.** Dedicated append-only SQLite ledger, frozen registry, cited operator CLI, standalone delayed-SIP collector, bounded SEC metadata lookup, correction/recollection history, and read-only chronological export implement v0.1. Collection defaults off and has no engine hook. Deterministic tests cover registration, timing, recovery and no trading consumers. | Review and configure the standalone workflow, register events and collect prospective evidence. Dashboard rendering is a separate PR using the read-only projection and synthetic fixture workflow. See [`docs/earnings_observation_operations.md`](docs/earnings_observation_operations.md) and [`docs/earnings_cluster_observation_contract.md`](docs/earnings_cluster_observation_contract.md). |
| ~~`11.53` Protective stop anchored to signal close instead of fill~~ | ✅ **CLOSED 2026-08-29.** Five SMA/fractional MARKET entries exercised the fill-anchor path; all four material-drift entries deployed about 100% of budget, and the two completed stop exits reconciled to about −1R. A small-drift entry caused harmless replacement churn. | No further work. Donchian STOP_LIMIT sizing remains separate under `11.54`. |
| ~~`11.54` Donchian STOP_LIMIT risk deployment~~ | ✅ **CLOSED — conservative under-deployment accepted.** Fill-anchored stops work and six completed stop exits reconciled near −1R. Sizing against the limit cap preserves the worst-fill risk guarantee. | Do not add trigger-based sizing complexity. Possible foregone upside belongs to `11.54a`, after winning trades exist. |
| `11.54a` Donchian STOP_LIMIT opportunity-cost audit | ⏸ **PARKED — current-version exits now exist, but none is a winner.** Conservative sizing may leave profit on the table, but losing exits cannot measure foregone upside. | After winning current-configuration STOP_LIMIT trades close, compare realized profit with the same exits at full risk-budget deployment. Investigation only; any sizing change requires separate evidence and review. |
| ~~`11.58` Trade evidence integrity: risk dollars and zero reference prices~~ | ✅ **CLOSED 2026-09-03.** Exact-zero values were missing-data sentinels, not real prices, and did not corrupt realized P&L or slippage. | Genuine references are preserved; unknown and structural MLEG references use NULL. Historical zero sentinels migrate to NULL without invented backfills. |
| ~~`11.55` Strategy scale-out experiment~~ | ❌ **RETRACTED.** Once the production 2×ATR stop was included, every tested SMA scale-out variant underperformed baseline. | Do not implement for SMA. The separate bot-wide partial-exit contract remains `11.65`. |
| ~~`11.56` Donchian early-drawdown entry filter~~ | ✅ **CLOSED — evidence did not support a rule.** Early drawdown did not separate winners from losers, and candidate thresholds mainly selected dates and the retired sizing regime. | Reopen only after at least 30 closed trades under current sizing and fill-anchored stops, using a pre-registered test. |
| ~~`11.57` Credit-spread delta-input correction~~ | ✅ **SHIPPED.** Strike selection now uses live spot; QQQ uses VXN-scaled volatility while SPY uses VIX; concurrency is limited to one spread per instrument. | Implementation closed. Continue outcome and entry-walk evidence under `11.63`; revisit only if new pick logs show material target-delta drift. |
| ~~`11.59` Donchian regime gate~~ | ✅ **SHIPPED IN PR #113.** Donchian allows TRENDING, RANGING, and VOLATILE regimes while blocking BEAR; unknown regime data fails closed. | Keep pre/post-2026-08-18 evidence separate. No further gate work without new evidence. |
| `11.60` Donchian correlated-entry heat cap | 🔄 **OBSERVATION MODE ACTIVE; enforcement off.** The historical evidence still contains only two would-block cases. Twenty-five newer durable Donchian candidate observations were all below the 1.60%-of-equity ceiling, so the resolved would-block sample has not grown enough to support enforcement. | Keep collecting would-block outcomes. Two events are not enough to authorize enforcement. |
| ~~`11.67` Align stock arrival quotes with the configured live feed~~ | ✅ **FIXED 2026-09-03.** `ALPACA_DATA_FEED` now controls both live stock bars and stock arrival quotes, and `arrival_quote` events record the feed actually requested. Invalid values fail closed. | Keep the main switch at `iex` until real-time SIP entitlement is active and verified. Offline research, leveraged trend's completed delayed-SIP daily bars, and OPRA option quotes remain deliberate exceptions. |
| `11.47` SPY options secondary levers (parked) | Backtest hints the hard SL and trailing stop may be suboptimal, but they are second-order vs the VIX gate | SL sweep is ~P&L-neutral 20–50% in the daily-BS model (which can't see intraday premium noise that trips the live 25% stop); winners ride to time-stop while the trailing stop exits mediocre trades early. Re-open with: widen SL to ~35% and/or loosen the trail, tested on a fill-aware model or ≥10 more live closes. Reproduce via `backtest/spy_options_backtest.py` stop-loss sweep. |

### P2 — Future Enhancements

| Item | Why It Matters | Acceptance |
|---|---|---|
| MLEG walk cancel acknowledgement | **DEFERRED — very low priority while credit spread is the only MLEG consumer and may be disabled.** Alpaca cancellation is asynchronous, and the shared entry/close walk can advance after requesting cancellation but before terminal acknowledgement. Fixing the shared workers would benefit any future MLEG strategy, not just credit spread. | Reopen before an MLEG strategy is retained, expanded, or added. Require terminal canceled/fill/reject truth before advancing a rung while preserving partial-fill and no-market-fallback contracts. See `docs/mleg_close_design.md` “Cancel-then-submit race.” |
| Alpaca SDK 0.44 upgrade | The runtime still has `alpaca-py 0.43.2`; 0.44.0 adds official trading-stream reconnect hardening but also introduces breaking client-side order-price validation. The bot's custom `StreamManager` remains necessary for lifecycle gap recovery, so the dependency update is separate from local reconnect fixes. | Pin `alpaca-py==0.44.0` in a dedicated PR; run the full suite plus paper smoke checks for equity OTO/STOP_LIMIT, fractional orders, option GTC submit/replace, and MLEG entries/exits before deployment. |
| `11.64-I` Leveraged-index trend implementation | ✅ **MERGED AND PAPER ACTIVE.** Typed notional/signal-exit lifecycle policy, cold-start target reconciliation, four-slot dashboard aggregation, and paper-only activation are deployed. | Implementation review is complete. Operational evidence now belongs to `11.64`. |
| `11.64` Leveraged-index trend strategy | 🔄 **PAPER EVIDENCE COLLECTING.** All four initial cold-start positions closed for about -$6,156. They were opened after the operator enabled the strategy mid-cycle, not on fresh signal transitions. The operator considers these losses expected and requests no further work on them now. Live activation remains unauthorized. | Wait for fresh signal-driven cycles before judging entry selection. Complete holdout, correlation, product-filter, and pre-2016 stress reviews before any live proposal. |
| `11.65` Strategy-driven partial exits / scale-out contract | **OPEN — bot-wide future feature; separate from operator reduction.** The substrate supports partial-close orders, residual quantity, and lifecycle P&L. Operator `reduce-position --qty` can manually reduce single-leg equities or options in whole units, but `SignalFrame.exits` remains a boolean full-close signal. | Design a typed strategy partial-exit intent. MLEG support remains separate. Require restart, duplicate-dispatch, partial-fill, accounting, and residual-protection tests before any strategy uses it. |
| `11.66` Leverage-aware effective-exposure admission | **OPERATOR-DEFERRED; MAY NEVER BE IMPLEMENTED.** Current gross exposure measures ETF notional while metadata also records stated/stress exposure. Enforcing another ceiling could suppress the leveraged strategy's intended capital-growth experiment, so it is not part of current paper behavior and is not automatically required. | Reopen only if leveraged trend becomes a serious live candidate and the operator explicitly wants an additional effective-exposure limit after reviewing its observed drawdowns and concentration. Do not infer leverage from ticker names or enforce an uncalibrated multiplier. |
| ~~Lifecycle-first startup ownership restoration~~ | ✅ **MERGED IN PR #145 AND PAPER-EXERCISED 2026-09-04.** Broker truth decides what exists; lifecycle identity restores single-leg ownership before legacy trade replay. | Twelve broker positions restored from lifecycle rows and startup entered NORMAL mode. MLEG spreads intentionally remain trade-ledger restored. |
| `11.52b` Daily-bar readiness assumption | **PARKED.** The 15:00 UTC readiness cutoff is correct for the US equities the bot trades, but would be wrong for other sessions. | Reopen only if the bot adds a non-US-equities session, US hours change, or feed publication timing changes; then retain each calendar day's actual open time. |
| ~~`11.52a` Delayed-SIP cache-gap boundary~~ | ✅ **SHIPPED IN PR #102.** Repair requests stay inside the delayed-SIP request window and do not retire the current session before its bar is available. | Closed. |
| `11.52c` Adjustment revisions in the daily bar cache | Implemented after SOXX's November 2026 split left older cached bars on the old share basis. Daily `all` and `split` tail requests overlap completed sessions and rebuild the whole cache when Alpaca rebases a bar. A failed rebuild blocks the affected data request and retries on the next read. | SOXX cache refreshed from Alpaca. Keep cache integrity checks at the shared fetcher boundary. |
| `11.52d` Historical ticker reuse | Removed unrelated pre-listing rows from SN, SNOW, and SPCX. The paper bot compares Alpaca asset IDs and flags changes without rebuilding. The operator can confirm a continuation or archive only a verified reused ticker for a listing-date-scoped rebuild. | Review flagged identities using exchange or issuer evidence. See [the cache review procedure](docs/runtime_cache_cycle_audit.md#3-runtime-data-path-inventory). |
| ~~`11.52` Bar-cache gap integrity~~ | ✅ **FIXED.** Cache coverage follows returned bars, diagnostics cannot truncate cache files, and independent calendar checks repair interior gaps with a two-strike absent-session rule. | Closed; reopen only on a verified cache hole. |
| ~~`11.51` Trade position-type integrity~~ | ✅ **FIXED.** `TradeRecord.position_type` is required and validated against the canonical vocabulary, preserving the single-leg order-id uniqueness constraint. | Closed. |
| ~~`11.50` Cross-instrument slippage aggregation~~ | ✅ **SHIPPED.** P&L reports segment execution-quality bps by instrument class instead of pooling equities and options. | Closed. |
| Dynamic watchlists (`11.1`) | Static universes are operationally simple; dynamic rotation needs durable ownership proven first | Dynamic source supports refresh cadence and never abandons open positions |
| `11.48b` Long-term risk-target maintenance | Static targets depend on periodic watchlist-volatility checks; drift is safe because caps only reduce risk. | Park until dynamic watchlists. Then add an automated coverage and clip-rate check before changing targets. |
| `11.62` Portfolio-level heat ceiling | **DEFERRED pending more `11.60` evidence.** Per-sleeve heat caps do not bound total initial risk across the book, but only two Donchian would-block events exist. | Collect more `11.60` observations, then audit aggregate heat and propose a simple policy before implementation. |
| `11.61` Entry-candidate ranking | 🔄 **OBSERVATION ACTIVE; ranking off.** RSI, Donchian, and SMA share one reporting framework with strategy-specific replay. The 17 older RSI v1.1 refused shadows were refreshed on 2026-11-27 with their historical fill-anchored stop. RANGING comparisons now resolve RSI 10/10 selected and 19/19 refused, Donchian 9/17 selected and 11/37 refused, and SMA 1/1 on each side. VOLATILE has no selected-versus-refused contention group yet. | Continue separately by strategy and allowed regime; require repeated groups and later-sample validation before any ranking rule. Corrected counterfactuals are simulations, not trades. See [`docs/entry_candidate_observation.md`](docs/entry_candidate_observation.md). |
| ~~RSI GTC limit stop anchoring~~ | ✅ **FIXED.** New RSI entries preserve their intended ATR distance from the actual final fill. The durable entry row records the anchor policy, reconciliation completes delayed/restart cases, and failed replacement restores the prior stop. RSI is version 1.1; older orders remain reference-anchored. | Closed. Candidate replay contract v3 uses fill anchoring while historical v2 evidence keeps its recorded reference policy. |
| Calibrated sector caps (`11.8`) | Sector exposure is observable; caps should be data-driven, not blanket | Add targeted caps only if paper exposure shows a real concentration problem |
| Dynamic strategy allocation (`11.9`) | Could improve capital efficiency once each sleeve has enough live/paper evidence | Weight suggestions based on expectancy/Sharpe with operator approval. *When implemented, key `SleeveAllocator` reserve/release on `(strategy, position_uid)` per `docs/operator_controls_proposal.md` §17.* |
| `11.9a` Regime-based entries and capital allocation | **INVESTIGATE.** Use paper evidence to decide which strategies should open new positions in each regime and where unused allocation can help. | Design an operator-approved table that enables or pauses new entries and sets sleeve budgets on confirmed regime changes. Reallocate only available capital within risk caps or hold it as cash. Count open positions and pending orders against capacity and preserve normal exits and protection. Validate in paper before adopting. |
| Defensive cash sweep (`11.45`) | Idle capital during prolonged BEAR/VOLATILE regimes loses purchasing power | SGOV/BIL-style posture only after strict prolonged-BEAR confirmation and recovery state machine |
| ~~Same-underlying single-leg options ownership~~ | ✅ **IMPLEMENTED.** Single-leg options use lifecycle UUIDs while exact OCC symbols isolate broker holdings and accounting. Different strategies may own different contracts on the same underlying; exact-contract overlap remains blocked. | Closed. Restart restore, exits, partial reduce, allocator accounting, and dashboard rows are exact-contract aware. One active position per `(strategy, underlying)` remains the initial policy. Dispatch-time pre-registration now uses the lifecycle uid as well: the async `ACCEPTED` result had omitted it, so a canceled entry left ownership behind (false external close, zero-quantity trade row) and a filled entry's re-register raised and stopped the engine. An async option entry that cannot get a durable uid is now refused before submission ([PR #167](https://github.com/francomarb/trading-bot/pull/167)). |
| ~~Read-only lifecycle identity in dashboard~~ | ✅ **IMPLEMENTED — DISPLAY ONLY.** Open equity and single-leg option rows show their exact `position_uid` from the durable lifecycle store. The lookup is read-only, exact-owner and strategy matched, and omits ambiguous identities rather than guessing. | Closed. The unsecured dashboard remains non-mutating: it has no close, reduce, cancel, pause, or resume controls. Any future command UI requires a separate authenticated, access-controlled security design and review. |
| ~~Backtest reconcile by lifecycle ID~~ | ✅ **IMPLEMENTED.** Paper positions are grouped by `position_uid` and matched one-to-one to deterministic backtest round trips through the recorded signal bar. Price-nearest matching and the obsolete automatic GO/NO-GO verdict are removed. | Current identity-exact scope is SMA MARKET and Donchian DAY STOP_LIMIT replay. Backtest exits remain model comparisons, not broker-execution parity. Pre-signal-anchor history, RSI's resting GTC LIMIT, options, MLEG spreads, paired-symbol leveraged trades, and configuration mismatches remain explicitly unresolved rather than guessed. |
| `trades.parent_position_uid` column | For rolls/derived positions | Add when the rolls/derived-positions feature is designed — bundle into that PR. Per `docs/operator_controls_proposal.md` §8. |
| Option-trailing mirror column removal | **OPEN — not a simple column drop.** `alpaca_stop_order_id` is duplicated, but `stop_order_status` also carries attempt outcomes the normalized order substrate cannot represent. | Add an attempt-outcome model and broker-status adapter, migrate remaining readers, then remove mirrors only after parity evidence. |
| Option-trailing consumer migration | **OPEN — organic adoption.** Readers should use `get_by_occ_joined` for substrate-authoritative order identity. | Migrate each dashboard/health/reporting consumer when next changed; no horizontal refactor is justified alone. |
| ~~Stop-fill legacy fallback removal~~ | ✅ **SHIPPED 2026-08-14.** Substrate events are the sole immediate stop-fill path; broker-history reconciliation remains the recovery path for a rare missing substrate row. | Closed; reopen only if the substrate-write CRITICAL occurs. |
| ~~MLEG partial-close residual reconciliation~~ | ✅ **SHIPPED IN PR #72.** Spread close rows and duplicate-dispatch locks are durable across restart. | Closed. |
| ~~Spread `entry_primary` per-order substrate rows~~ | ✅ **IMPLEMENTED.** Every new MLEG entry writes its parent and `entry_primary` intent before worker dispatch, attaches the current Alpaca order ID durably, and records fill/cancel/partial outcomes. Quantity rollups use entry/exit roles so SELL-to-open spreads reconcile correctly. | Closed. Confirmed partial fills cancel the remainder and retain only filled contracts; an unconfirmed remainder stays unresolved and blocks further rungs. Attempts ending before Alpaca accepts an order correctly retain a NULL broker ID. Historical spreads are not backfilled, so the no-entry guard remains as legacy protection. |
| ~~Spread lifecycle realized-P&L rollup~~ | ✅ **FIXED IN PR #123.** Spread rows now use the canonical lifecycle identity and refresh the parent after partial or full closes. | Closed. Current paper audit found 6 spread parents and zero realized-P&L mismatches. |
| Operator command for a stuck MLEG `partial_close` placeholder | **EVENT-GATED.** No spread partial fill has occurred; production spreads remain one contract and manual SQL is the emergency procedure. | Before allowing spread quantity above one, explicitly design and test close-walk residual handling (wait/cancel/retry/operator resolution). Build the operator command when a real partial fill makes the placeholder load-bearing, or as part of that broader MLEG work. |

---

## Completed Milestones

| Area | Current State |
|---|---|
| Environment and config | Python 3.12 project, `alpaca-py`, `config/.env`, paper/live credential separation |
| Data layer | Alpaca historical bars, Parquet cache, validation, freshness checks, retry/backoff |
| Indicators | Hand-rolled SMA, EMA, ATR, RSI, ADX |
| Strategy framework | `BaseStrategy`, `SignalFrame`, `StrategySlot`, `WatchlistSource`, structured edge-filter decisions |
| Backtesting | vectorbt runner, slippage/commission modeling, look-ahead-safe next-open execution, reconciliation tooling |
| Risk manager | Position sizing, ATR stops, prior-close daily (percentage) halt that re-engages after same-day recycle and recomputes after broker baseline rollover, universal entry-only submit guards, loss streak cooldown, broker-error and slippage kill switches |
| Broker execution | Alpaca wrapper, market/limit/OTO/fractional paths, option worker, MLEG worker, stream-first fills |
| Engine | Restart-safe cycle, startup reconciliation, external-close detection, state snapshot, per-strategy slots |
| Reporting | SQLite trade log; lifecycle-aware daily/weekly P&L (completed-session scheduler, broker equity path, and no shutdown-as-EOD); alerts; five-page read-only operator dashboard; Strategy Health & Edge reports |
| Allocator | 85/15 pool model, per-strategy sleeves, stretch borrowing for equity only, HWM drawdown gate (paper observation-only by default; live protected) |
| Regime and sector context | BEAR/VOLATILE/TRENDING/RANGING detector with ATR% floor; sector resolver/gauge and strategy-specific policies |
| Active strategy set | SMA, RSI, Donchian, Leveraged Trend, SPY Options; Credit Spread disabled |
| Position abstraction | Lifecycle-first single-leg startup ownership; UUID-keyed spreads remain trade-ledger reconstructed; exact-OCC conflict guard |

---

## Completed Phase Summary

| Phase | Summary | Status |
|---|---|---|
| 1 | Environment setup and Alpaca paper connectivity | ✅ Complete |
| 2 | Market data pipeline, cache, freshness, validation | ✅ Complete |
| 3 | Technical indicator library | ✅ Complete |
| 4 | Strategy framework and SMA baseline | ✅ Complete |
| 5 | Backtesting and reconciliation harness | ✅ Complete |
| 6 | Risk management gate | ✅ Complete |
| 7 | Broker integration and order execution | ✅ Complete |
| 8 | Trading engine main loop | ✅ Complete |
| 9 | Trade reporting, PnL, alerts | ✅ Complete |
| 9.5 | Forward-test infrastructure | ✅ Complete, folded into Phase 10 paper gate |
| 10 | Pre-live stabilization | 🔄 Mostly code-complete; live blockers remain |
| 11 | Advanced portfolio/options enhancements | 🔄 In progress; many items are paper-watch follow-ups |

---

## Durable Design Decisions

- Paper first, live only after evidence.
- Broker state is source of truth; startup reconciliation is mandatory.
- Strategies are pure signal generators; execution and risk live outside strategies.
- Single-leg trades pass through `RiskManager.evaluate`; defined-risk MLEG spreads use strategy max-loss sizing plus sleeve gates.
- Exits are never blocked by edge filters, regime gates, or sleeve capacity.
- Mandatory macro SMA entry gates fail closed when history is insufficient;
  an unavailable indicator must never silently weaken an entry policy.
- New filters should return `EdgeFilterDecision`, not only boolean Series.
- Options and spreads must use broker-supported Alpaca SDK paths; avoid home-grown execution behavior when the SDK provides a native route.
- Slippage metrics must separate execution quality, implementation shortfall, and stop-gap erosion; no operator-facing slippage number should exist without an explicit stored benchmark contract. See `docs/slippage_unification_design.md`.
- Realized P&L and restart state use broker fill cost basis, never the strategy's decision/reference price; reference prices remain execution-quality and signal-analysis metadata.
- Operator-facing report fields must come from authoritative runtime data, never silent defaults. Daily/weekly P&L wiring now uses trade-log realized P&L, broker position unrealized P&L, and the persisted/broker-reconciled intraday equity path.
- Per-strategy stop-risk targets size equity entries (`STRATEGY_RISK_PER_TRADE_PCT`, 11.48). Decision budget, approved risk, binding cap, and launch multiplier are stored before submission; fill-time risk is separate. Recheck target coverage when watchlists change.
- RSI watchlist selection is forward-oriented: only durable price, dollar
  liquidity, company size, and affirmative solvency determine membership.
  Temporary technical state and historical RSI outcomes are reference-only and
  never reject or rank a company. The target pool is 50 names; open RSI
  positions remain temporarily included until flat so signal exits are not
  orphaned. See `docs/rsi-watchlist-selection.md`.
- Donchian watchlist selection follows the same forward-oriented separation:
  durable price, delayed-SIP dollar liquidity, company size, and affirmative
  solvency determine the 100-name static opportunity pool. Momentum,
  52-week-high proximity, and historical breakout outcomes are diagnostic only.
  Open holdings remain protected until flat. See
  `docs/donchian-watchlist-selection.md`.
- SMA watchlist selection uses the same durable-company contract and ranks the
  100-name opportunity pool by delayed-SIP dollar liquidity. Current trend,
  crossover history, volatility, FCF, revenue, biotech, and sector are
  diagnostics; runtime signal/filter/risk gates decide whether a member is
  tradable. Lifecycle-preservation removals create a new config hash and must
  be recorded as an evidence boundary. See `docs/sma-watchlist-selection.md`.
- Same-underlying single-leg option strategies must use separate exact OCC contracts; never bypass the exact-contract conflict guard.
- Do not tune paper-watch parameters pre-emptively; audit first, change second.
- `position_uid` is project-wide lifecycle identity, generated before broker submission and persisted in `position_lifecycle`. Operator controls and the per-order substrate use it today. Single-leg startup ownership is lifecycle-first. MLEG entry-order recovery is lifecycle-exact, while spread ownership reconstruction intentionally remains trade-ledger based because its two OCC legs live in the spread trade rows rather than the one-row combo-order substrate.

---

## Deferred Or Parked Ideas

These are intentionally not active roadmap items unless promoted with fresh evidence.

| Idea | Current Disposition |
|---|---|
| Cluster earnings reaction strategy | The v0.1 observation ledger and standalone collection workflow are implemented under [`docs/earnings_cluster_observation_contract.md`](docs/earnings_cluster_observation_contract.md); operational evidence is pending and the strategy remains parked. No scoring, ranking, engine integration, paper orders, or strategy activation is authorized. |
| Bollinger Squeeze strategy | Implemented but parked; low backtest Sharpe and better suited to options/multi-timeframe overlays |
| Blanket sector caps | Rejected for now; would paralyze tech/semis-heavy strategy universes |
| VIX as primary regime detector | Superseded by ATR% floor audit; VIX remains useful for options context |
| Per-symbol cooldown after loss | Audit first; blanket cross-strategy cooldown likely conflicts with Donchian/SMA semantics |
| SMA RSI-overbought gate | Audit first; trend-following entries may naturally occur at high RSI |
| RSI SPY-50 smoothing | Reframed by PR #70: hard gate relaxed to a 1% band. Further smoothing/removal is parked until paper-watch evidence shows the band is still over-protective. |
| Alpaca trailing stops, VWAP/TWAP, extended hours | Not relevant at current strategy cadence/size; revisit only if a strategy needs them |
| Donchian trailing broker stop | ✅ **CLOSED — static stop retained.** The 2016–2024 SIP comparison found no meaningful risk-adjusted benefit from Donchian-low or chandelier trailing stops. Reopen only for a documented live giveback case that materially contradicts the aggregate result. See `docs/donchian_trail_investigation.md`. |
