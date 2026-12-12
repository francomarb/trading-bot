import os
from datetime import datetime, timezone

from dotenv import load_dotenv

load_dotenv("config/.env")

# ── Paper vs live environment selection (Phase 10.B1) ───────────────────────
# Set LIVE_TRADING=true only after scripts/preflight.py exits 0.
# All credential and DB routing derives from this single flag.
LIVE_TRADING: bool = os.getenv("LIVE_TRADING", "false").lower() in ("true", "1", "yes")

_ALPACA_API_KEY_PAPER: str | None = os.getenv("ALPACA_API_KEY")
_ALPACA_SECRET_KEY_PAPER: str | None = os.getenv("ALPACA_SECRET_KEY")
_ALPACA_API_KEY_LIVE: str | None = os.getenv("ALPACA_API_KEY_LIVE")
_ALPACA_SECRET_KEY_LIVE: str | None = os.getenv("ALPACA_SECRET_KEY_LIVE")

ALPACA_API_KEY: str | None = _ALPACA_API_KEY_LIVE if LIVE_TRADING else _ALPACA_API_KEY_PAPER
ALPACA_SECRET_KEY: str | None = _ALPACA_SECRET_KEY_LIVE if LIVE_TRADING else _ALPACA_SECRET_KEY_PAPER
ALPACA_PAPER: bool = not LIVE_TRADING

# Data feed selection (Phase 10)
#
# Main live stock-feed switch for engine bars and arrival quotes. Paper uses
# 'iex' (free, real-time). Do not select 'sip' until a real-time SIP
# subscription is active and verified: Basic accounts may query delayed SIP
# history, but SIP latest endpoints require the paid subscription.
#
# Deliberate exceptions are not competing live-feed switches: offline research
# uses BACKTEST_DATA_FEED, leveraged_trend uses completed delayed-SIP daily bars,
# and option quotes use Alpaca's OPRA option-data path.
ALPACA_DATA_FEED: str = os.getenv("ALPACA_DATA_FEED", "iex").lower()

# First US trading session for the current issuer, verified after a ticker
# reuse incident. Use UTC midnight so the first session's daily bar is kept.
HISTORICAL_TICKER_LISTING_STARTS: dict[str, datetime] = {
    "SN": datetime(2023, 7, 31, tzinfo=timezone.utc),
    "SNOW": datetime(2020, 9, 16, tzinfo=timezone.utc),
    "SPCX": datetime(2026, 6, 12, tzinfo=timezone.utc),
}
HISTORICAL_IDENTITY_CHECK_SECONDS: int = 3600

# Offline / backtest data feed. Basic Alpaca accounts can query SIP
# historical data with a 15-minute delay at no extra cost — perfect for
# backtests, calibration jobs, walkforward audits, and any analysis that
# doesn't need real-time bars. The fetcher enforces the 15-min cutoff
# automatically (see data/fetcher.py SIP end-clamp). Use this constant in
# backtest/audit scripts; the live engine continues to read
# ALPACA_DATA_FEED (= 'iex' on paper).
#
# Why this matters: SIP gives true consolidated-tape volume, so filter
# liquidity floors are interpretable in plain English. With 'iex' the
# fetcher applies a static 20x synthetic-SIP volume multiplier
# (utils.market.apply_synthetic_sip_volume), which is approximately right
# for liquid mega-caps and noticeably off for less-liquid names. Switching
# offline analysis to SIP removes the approximation.
BACKTEST_DATA_FEED: str = os.getenv("BACKTEST_DATA_FEED", "sip").lower()

# ── Arrival-quote staleness guard (10.D1) ───────────────────────────────────
# Maximum age of the configured live stock quote used as the arrival benchmark.
# execution-quality slippage. Older quotes are rejected, which routes the row
# to `fallback_latest_close` / quality='fallback' instead of fabricating an
# `arrival_midpoint` / 'primary' reading.
#
# Why: the 2026-08-27 audit found 8 of 15 execution-quality MARKET samples were
# measured against a benchmark that did not describe the market. Verified
# against the SIP consolidated tape, the FILL landed inside the traded minute
# range while the BENCHMARK sat outside it — ARM's benchmark was 3.3% below the
# market, NVT's 2.2% above. All 8 were within 10 minutes of the open; the 7
# samples after 10:30 ET are all within ±6 bps of their fills. The defect is
# symmetric and `adverse = max(0, signed)` hides half of it: ARM logged a
# −428 bps "price improvement", which a market order cannot achieve.
#
# PROVISIONAL — this threshold is not calibrated, because quote age was never
# recorded before this change. `fetch_latest_quote` now emits an
# `arrival_quote` event carrying `age_seconds` and `spread_bps` on every
# capture, accepted or rejected. Revisit once ~20 events exist.
#
# It also has to be said that staleness is only ONE of two hypotheses for the
# audit's finding. The other is that the IEX BBO was fresh but unrepresentative
# — IEX is a single venue at ~2-3% of consolidated volume, and its book can be
# wide or thin in the opening minutes. If the recorded ages come back small
# while `spread_bps` comes back large, the age guard is treating the wrong
# cause. `ARRIVAL_QUOTE_MAX_SPREAD_BPS` below now handles that case; paid SIP
# remains the higher-quality feed option.
#
# What Alpaca actually documents (checked 2026-08-28):
#   - Latest endpoints are NOT freshness-filtered. Market Data FAQ: "the data
#     is never manipulated in any way. These endpoints always return the data
#     as it was received at the time." The endpoint hands back the last quote
#     it received however old it is, so validating age is the CALLER's job.
#     https://docs.alpaca.markets/us/docs/market-data-faq
#   - Quotes carry the field to check it with: `t`, "RFC-3339 formatted
#     timestamp with nanosecond precision".
#     https://docs.alpaca.markets/us/docs/real-time-stock-pricing-data
#   - There is NO official staleness threshold. No max age, no recommended
#     window, no guidance on validating quote age anywhere in the docs or
#     forum. 30 is OURS — not a vendor-recommended value. (Alpaca does ship
#     `data_timeout` staleness detection for STREAMING, disabled by default,
#     and nothing equivalent for the REST latest-quote endpoint.)
#   - Alpaca staff advise AGAINST IEX for quotes: "if specifying feed=iex
#     there can be a lot of 0 price and size quotes", and "do not specify IEX"
#     unless testing or wanting an estimate. Their freshness assurance is
#     explicitly conditioned on the full feed — "one can generally expect
#     there always to be a quote ... when fetching full market data". IEX is
#     ~2.5% of US equity volume.
#     https://forum.alpaca.markets/t/understanding-quote-data/13098
#
# That last point raises the odds on the fresh-but-unrepresentative
# hypothesis: a sparse book is exactly what Alpaca describes. It also
# validates the existing `bid <= 0 or ask <= 0` guard, which rejects the
# condition they name.
#
# Real-time SIP requires the paid Algo Trader Plus subscription. Basic-tier
# historical SIP may be queried with a delay, but the latest SIP endpoint
# requires the subscription; it does not provide a free delayed quote.
ARRIVAL_QUOTE_MAX_AGE_SECONDS: float = float(
    os.getenv("ARRIVAL_QUOTE_MAX_AGE_SECONDS", "30")
)

# Expected execution cost for MARKET orders in bps. Shared with the backtest
# default and defined here so the quote-precision guard cannot silently drift
# away from the model it protects.
SLIPPAGE_MODEL_MARKET_BPS = 5.0

# By default, half-spread uncertainty may be no larger than the full MARKET
# model (`max spread = 2 * modeled bps`). Wider quotes remain observable but
# cannot certify an arrival midpoint; rejecting the measurement does not block
# the order. The environment override supports a deliberately separate cap.
ARRIVAL_QUOTE_MAX_SPREAD_BPS: float = float(
    os.getenv(
        "ARRIVAL_QUOTE_MAX_SPREAD_BPS",
        str(2.0 * SLIPPAGE_MODEL_MARKET_BPS),
    )
)

# Derived base URL — used only by legacy verify scripts; alpaca-py uses the
# `paper=` flag on TradingClient directly.
ALPACA_BASE_URL = (
    "https://paper-api.alpaca.markets" if ALPACA_PAPER
    else "https://api.alpaca.markets"
)

# WebSocket connection management (Phase 11.21)
# Conservative defaults: detect dead sockets quickly, but do not churn on
# minor blips. The stream manager owns ping/pong heartbeats directly.
STREAM_HEARTBEAT_INTERVAL_SECONDS: float = float(
    os.getenv("STREAM_HEARTBEAT_INTERVAL_SECONDS", "15")
)
STREAM_HEARTBEAT_TIMEOUT_SECONDS: float = float(
    os.getenv("STREAM_HEARTBEAT_TIMEOUT_SECONDS", "10")
)
STREAM_RECONNECT_BASE_DELAY_SECONDS: float = float(
    os.getenv("STREAM_RECONNECT_BASE_DELAY_SECONDS", "1")
)
STREAM_RECONNECT_MAX_DELAY_SECONDS: float = float(
    os.getenv("STREAM_RECONNECT_MAX_DELAY_SECONDS", "30")
)

# alpaca-py does not currently expose REST request timeouts on its concrete
# TradingClient / historical-data client constructors.  A thin shared requests
# adapter applies these connect/read ceilings to every runtime Alpaca client.
# SDK-native 429/504 retries remain authoritative; bot-side retrying is limited
# to safe reads for transport/other transient failures.
ALPACA_HTTP_CONNECT_TIMEOUT_SECONDS: float = float(
    os.getenv("ALPACA_HTTP_CONNECT_TIMEOUT_SECONDS", "5")
)
ALPACA_HTTP_READ_TIMEOUT_SECONDS: float = float(
    os.getenv("ALPACA_HTTP_READ_TIMEOUT_SECONDS", "20")
)
ALPACA_SAFE_READ_MAX_ATTEMPTS: int = int(
    os.getenv("ALPACA_SAFE_READ_MAX_ATTEMPTS", "2")
)
ALPACA_SAFE_READ_RETRY_DELAY_SECONDS: float = float(
    os.getenv("ALPACA_SAFE_READ_RETRY_DELAY_SECONDS", "1")
)

# Startup-only Yahoo sector classification is optional metadata. Keep it from
# delaying broker safety work or the first trading cycle indefinitely.
SECTOR_CACHE_TOTAL_TIMEOUT_SECONDS: float = float(
    os.getenv("SECTOR_CACHE_TOTAL_TIMEOUT_SECONDS", "30")
)

# Broker order confirmation window
# Give Alpaca enough time to stream or surface slower fills before we classify
# an order as timed out. This especially matters for fractional entries, which
# can fill in multiple chunks over more than a few seconds.
ORDER_CONFIRM_TIMEOUT_SECONDS: float = float(
    os.getenv("ORDER_CONFIRM_TIMEOUT_SECONDS", "240")
)

# A successful DELETE only proves Alpaca accepted the cancellation request.
# Dependent SELL orders must wait for terminal broker status and released qty.
ORDER_CANCEL_CONFIRM_TIMEOUT_SECONDS: float = float(
    os.getenv("ORDER_CANCEL_CONFIRM_TIMEOUT_SECONDS", "15")
)

# Broker order confirmation window — broker-resting STOP_LIMIT entries (PLAN 11.47).
# Resting orders are EXPECTED to be unfilled at submit time (the stop arms only
# when price trades through the trigger). Polling for 240s would stall the
# serial symbol loop for every Donchian submission; the substrate's
# WebSocket / cycle reconcile / startup reconcile drains capture the eventual
# fill regardless. Keep the timeout long enough to capture the rare
# trigger-already-in-band intraday fill on submit, and short enough to release
# the cycle loop quickly.
RESTING_ENTRY_CONFIRM_TIMEOUT_SECONDS: float = float(
    os.getenv("RESTING_ENTRY_CONFIRM_TIMEOUT_SECONDS", "5")
)

# Single-leg option trailing-stop replacement quality gate.
# Alpaca paper fills are matched against current quotes, while the Positions
# API's current_price can reflect a non-executable mark or last trade. Keep the
# existing broker stop whenever the latest two-sided option quote cannot safely
# support a higher stop. These knobs affect price ratchets only; missing-stop
# creation and TIF/quantity repairs remain fail-safe.
OPTION_TRAILING_QUOTE_MAX_AGE_SECONDS: float = float(
    os.getenv("OPTION_TRAILING_QUOTE_MAX_AGE_SECONDS", "30")
)
OPTION_TRAILING_MAX_SPREAD_PCT: float = float(
    os.getenv("OPTION_TRAILING_MAX_SPREAD_PCT", "0.20")
)
OPTION_TRAILING_STOP_BID_BUFFER_PCT: float = float(
    os.getenv("OPTION_TRAILING_STOP_BID_BUFFER_PCT", "0.05")
)
# SPY Options Reversion — VIX-percentile entry gate (PLAN 11.46b graduation).
# The oversold-bounce edge only materializes in a TRENDING regime when implied
# vol is already elevated; a dip in a calm uptrend is noise/continuation that
# grinds the long call out on theta. Require today's VIX to sit at or above this
# percentile of its trailing ~1-year range (IVProxyResolver.resolve_rank(...).
# percentile — fraction of trailing closes ≤ today) before allowing a TRENDING
# entry. RANGING is a mean-reversion regime and trades on the SPY>100SMA gate
# alone; the gate is not enforced there.
#
# Threshold 0.60 chosen from the 2018–2025 production-mirrored backtest
# (backtest/spy_options_backtest.py) and confirmed 6/6 on the live paper sample
# (all six entries were TRENDING; the three winners had VIX percentile
# 0.64/0.75/0.85, the three losers 0.25/0.28/0.29). NOTE: this is the ≤-percentile,
# NOT the min-max rank — the winners' min-max rank was only 0.25–0.43, so a
# rank-based gate at 0.60 would have blocked them. SPYOptionsEdgeFilter reads
# this value; tests/test_spy_options_reversion.py asserts the parity.
SPY_OPTIONS_MIN_VIX_PERCENTILE: float = float(
    os.getenv("SPY_OPTIONS_MIN_VIX_PERCENTILE", "0.60")
)

# Temporary, opt-in forensic capture for the SPY options-reversion stop
# replacement investigation. Disabled means no diagnostic DB, extra broker
# reads, stream watches, or writes.
OPTION_STOP_REPLACE_AUDIT_ENABLED: bool = os.getenv(
    "OPTION_STOP_REPLACE_AUDIT_ENABLED", "false"
).lower() in ("true", "1", "yes")
OPTION_STOP_REPLACE_AUDIT_STRATEGY: str = os.getenv(
    "OPTION_STOP_REPLACE_AUDIT_STRATEGY", "spy_options_reversion"
)
OPTION_STOP_REPLACE_AUDIT_DB_PATH: str = os.getenv(
    "OPTION_STOP_REPLACE_AUDIT_DB_PATH",
    "data/diagnostics/option_stop_replace_audit.db",
)
OPTION_STOP_REPLACE_AUDIT_WINDOW_SECONDS: float = float(
    os.getenv("OPTION_STOP_REPLACE_AUDIT_WINDOW_SECONDS", "300")
)
OPTION_STOP_REPLACE_AUDIT_RETENTION_DAYS: int = int(
    os.getenv("OPTION_STOP_REPLACE_AUDIT_RETENTION_DAYS", "14")
)

# Multi-leg options entry watch window
# Credit spreads often need longer than single-leg options to fill at a fair
# net price. Give MLEG combo orders more time to work before we cancel them.
MLEG_ENTRY_WATCH_TIMEOUT_SECONDS: float = float(
    os.getenv("MLEG_ENTRY_WATCH_TIMEOUT_SECONDS", "180")
)

# ── MLEG close-walk profiles ────────────────────────────────────────────────
#
# Generic walk-and-market close logic for ANY multi-leg options strategy.
# A profile is a list of (price_expression, duration_seconds) tuples. The
# executor submits a limit at the computed price, waits ``duration``
# seconds for a fill, then cancels and advances to the next step. The
# `"market"` price expression is a sentinel — it submits a market order
# and does not wait (Alpaca fills it).
#
# Price expressions are parsed by ``utils.safe_expr`` against the
# whitelist {"mid", "bid", "ask"}. Compile-time validation runs at
# settings-load (see the validation loop below) so a typo blows up the
# bot at startup, not during a stop-loss close.
#
# Each MLEG strategy emits an exit-reason code from a fixed taxonomy when
# it decides to close a position. The engine looks up the matching
# profile and dispatches to the executor.
#
# Resolution order for picking a profile at runtime:
#   1. Per-instrument override (e.g. CREDIT_SPREAD_INSTRUMENTS["SPY"]["close_profiles"])
#   2. Per-strategy override (MLEG_CLOSE_PROFILE_OVERRIDES_BY_STRATEGY)
#   3. Global default (MLEG_CLOSE_PROFILES — this dict)
#
# Missing exit-reason keys in any override fall through to the next
# layer, so partial overrides are supported.

MLEG_CLOSE_REASONS: frozenset[str] = frozenset({
    "profit_target",       # winner — patient close, never escalate to market
    "stop_loss",           # loss — urgent close
    "time_stop",           # DTE-driven — moderately urgent
    "defensive_breach",    # defensive emergency (e.g. short strike ITM) — fast close
})

MLEG_CLOSE_PROFILES: dict[str, list[tuple[str, int]]] = {
    "stop_loss": [
        ("mid",                   30),
        ("mid + 0.25*(ask-mid)",  30),
        ("mid + 0.50*(ask-mid)",  30),
        ("mid + 0.75*(ask-mid)",  30),
        ("ask",                   30),
        ("market",                 0),
    ],
    "time_stop": [
        ("mid",                   30),
        ("mid + 0.33*(ask-mid)",  30),
        ("mid + 0.67*(ask-mid)",  30),
        ("ask",                   30),
        ("market",                 0),
    ],
    "defensive_breach": [
        ("mid + 0.50*(ask-mid)",  30),
        ("ask",                   30),
        ("market",                 0),
    ],
    "profit_target": [
        ("mid",                   30),
        ("mid + 0.25*(ask-mid)",  30),
        ("mid + 0.50*(ask-mid)",  30),
        # No market step — winners cancel cleanly and let the strategy
        # re-evaluate next cycle. A profit target that can't capture
        # after 90s of walking probably isn't actually at target anymore.
    ],
}

# Per-strategy overrides (partial; missing reasons inherit from MLEG_CLOSE_PROFILES).
# Empty by default; add entries here when a strategy needs different pacing.
# Example:
#   MLEG_CLOSE_PROFILE_OVERRIDES_BY_STRATEGY = {
#       "iron_condor": {
#           "stop_loss": [("mid", 45), ("ask", 30), ("market", 0)],
#       },
#   }
MLEG_CLOSE_PROFILE_OVERRIDES_BY_STRATEGY: dict[str, dict[str, list[tuple[str, int]]]] = {}

# End-of-session bypass: if remaining seconds in the regular session is below
# this threshold when a close decision fires, skip the walk and submit market
# directly. The default (210s ≈ 3.5 min) covers the longest walk
# (stop_loss: 5 × 30s = 150s) plus a 60s safety buffer for cancel/replace
# latency and fill-confirmation roundtrip.
#
# Rationale: Alpaca's mleg orders are day-TIF only, so a partial walk active
# at 15:59 EDT may not get its remaining steps in before session close.
# Better to take the market fill at 15:56 than to leave the position open
# overnight without a working stop.
MLEG_END_OF_SESSION_BYPASS_SECONDS: int = int(
    os.getenv("MLEG_END_OF_SESSION_BYPASS_SECONDS", "210")
)


def _validate_mleg_close_profile(
    reason: str,
    steps: list[tuple[str, int]],
    *,
    context: str,
) -> None:
    """Validate a single profile at config-load time. Raises on bad config."""
    from utils.safe_expr import UnsafeExpressionError, compile_price_expression

    if not isinstance(steps, list) or not steps:
        raise ValueError(
            f"{context}: profile for reason '{reason}' must be a non-empty list"
        )
    saw_market = False
    for i, step in enumerate(steps):
        if not isinstance(step, tuple) or len(step) != 2:
            raise ValueError(
                f"{context}: profile['{reason}'][{i}] must be a (expr, duration) tuple"
            )
        expr, duration = step
        if not isinstance(expr, str) or not isinstance(duration, int):
            raise ValueError(
                f"{context}: profile['{reason}'][{i}] expected (str, int), got "
                f"({type(expr).__name__}, {type(duration).__name__})"
            )
        if duration < 0:
            raise ValueError(
                f"{context}: profile['{reason}'][{i}] duration must be non-negative"
            )
        if expr == "market":
            # Sentinel — must be the last step, and the only "market" step.
            if saw_market:
                raise ValueError(
                    f"{context}: profile['{reason}'] has multiple 'market' steps"
                )
            if i != len(steps) - 1:
                raise ValueError(
                    f"{context}: profile['{reason}'] 'market' step must be last"
                )
            saw_market = True
        else:
            # All non-sentinel steps must be parseable price expressions.
            try:
                compile_price_expression(expr, allowed={"mid", "bid", "ask"})
            except UnsafeExpressionError as exc:
                raise ValueError(
                    f"{context}: profile['{reason}'][{i}] bad expression {expr!r}: {exc}"
                ) from exc


# Validate the global profiles at module import.
for _reason, _steps in MLEG_CLOSE_PROFILES.items():
    if _reason not in MLEG_CLOSE_REASONS:
        raise ValueError(
            f"MLEG_CLOSE_PROFILES: unknown reason '{_reason}'; "
            f"must be one of {sorted(MLEG_CLOSE_REASONS)}"
        )
    _validate_mleg_close_profile(
        _reason, _steps, context="MLEG_CLOSE_PROFILES"
    )

# Validate per-strategy overrides.
for _strat, _overrides in MLEG_CLOSE_PROFILE_OVERRIDES_BY_STRATEGY.items():
    for _reason, _steps in _overrides.items():
        if _reason not in MLEG_CLOSE_REASONS:
            raise ValueError(
                f"MLEG_CLOSE_PROFILE_OVERRIDES_BY_STRATEGY['{_strat}']: "
                f"unknown reason '{_reason}'"
            )
        _validate_mleg_close_profile(
            _reason, _steps,
            context=f"MLEG_CLOSE_PROFILE_OVERRIDES_BY_STRATEGY['{_strat}']",
        )

# ── MLEG entry walk (bounded) ───────────────────────────────────────────────
#
# The entry counterpart to MLEG_CLOSE_PROFILES. Same (expr, duration) shape,
# same expression grammar, driven by the same executor pattern — but walking
# DOWN from the mid toward the bid, because an entry receives credit where a
# close pays a debit.
#
# Why it exists: measured across every entry attempt 2026-05-01 → 2026-08-11,
# the single-shot mid-only entry filled 13 times in 49 attempts (27%). The
# offered credit did not predict the fill (27.8% under 14% of width vs 25.8%
# at 14%+), so the problem is not which spreads we pick — it is that we make
# exactly one offer and never concede.
#
# Three hard differences from the close profiles, all enforced in code, not
# convention (see execution/mleg_entry.py):
#   * NO "market" step is legal here. An unfilled entry costs nothing; an
#     unfilled close leaves risk on. Buying a fill at any price is exactly
#     the failure mode this design excludes.
#   * The walk never concedes below `min_credit_pct_of_width` — the rule that
#     says the spread is worth owning at all.
#   * The walk never concedes past the sleeve's approved max-loss budget.
#     Conceding credit RAISES max loss ((width − credit) × 100 × qty), so the
#     budget checked at decision time goes stale as the walk moves.
#
# Total duration is held at 180s — the same exposure window the single-shot
# path already used — so this changes the number of prices offered, not how
# long an entry attempt stays live.
MLEG_ENTRY_WALK_ENABLED: bool = (
    os.getenv("MLEG_ENTRY_WALK_ENABLED", "true").lower() == "true"
)

MLEG_ENTRY_WALK_PROFILE: list[tuple[str, int]] = [
    ("mid",                   60),
    ("mid - 0.34*(mid-bid)",  60),
    ("mid - 0.67*(mid-bid)",  60),
]

# Per-strategy overrides; empty by default. Same shape as the global profile.
MLEG_ENTRY_WALK_PROFILE_OVERRIDES_BY_STRATEGY: dict[str, list[tuple[str, int]]] = {}


def _validate_mleg_entry_profile(
    steps: list[tuple[str, int]],
    *,
    context: str,
) -> None:
    """Validate an entry-walk profile at config-load time.

    Reuses the close validator for shape/expression checks, then applies
    the two entry-only rules: no market sentinel at any position, and a
    total duration that does not exceed the entry watch timeout (so the
    walk cannot quietly extend how long an entry sits live).
    """
    _validate_mleg_close_profile("entry", steps, context=context)
    for i, (expr, duration) in enumerate(steps):
        if expr == "market":
            raise ValueError(
                f"{context}[{i}]: 'market' is not a legal entry step — an "
                "unfilled entry is a non-event, so the entry walk is "
                "limit-only by construction"
            )
        if duration <= 0:
            raise ValueError(
                f"{context}[{i}]: entry steps need a positive duration "
                f"(a 0s rung offers a price nobody can hit), got {duration}"
            )
    total = sum(d for _, d in steps)
    if total > MLEG_ENTRY_WATCH_TIMEOUT_SECONDS:
        raise ValueError(
            f"{context}: total walk duration {total}s exceeds "
            f"MLEG_ENTRY_WATCH_TIMEOUT_SECONDS={MLEG_ENTRY_WATCH_TIMEOUT_SECONDS:.0f}s "
            "— the walk must not extend how long an entry stays live"
        )


_validate_mleg_entry_profile(
    MLEG_ENTRY_WALK_PROFILE, context="MLEG_ENTRY_WALK_PROFILE"
)
for _strat, _steps in MLEG_ENTRY_WALK_PROFILE_OVERRIDES_BY_STRATEGY.items():
    _validate_mleg_entry_profile(
        _steps,
        context=f"MLEG_ENTRY_WALK_PROFILE_OVERRIDES_BY_STRATEGY['{_strat}']",
    )

# Strategy-specific watchlists
# Shared durable-company admission contract for the active RSI, Donchian, and
# SMA report-only selectors. Keep these values centralized: a strategy may add
# diagnostics or choose a different pool size, but must not silently redefine
# the common minimum history, price, liquidity, or company-size floor.
DURABLE_WATCHLIST_MIN_BARS = 260
DURABLE_WATCHLIST_MIN_MARKET_CAP = 2_000_000_000.0
DURABLE_WATCHLIST_MIN_PRICE = 10.0
DURABLE_WATCHLIST_MIN_AVG_DOLLAR_VOLUME_50 = 50_000_000.0

# SMA Crossover — 100-name durable-liquidity opportunity pool promoted
# 2026-09-28 from the completed-session delayed-SIP v3 report.
# Membership uses durable price, dollar liquidity, company size, affirmative
# solvency, and preferred share class only. Current technical state, FCF,
# revenue growth, ATR, and sector are diagnostics rather than membership gates.
# The strategy and runtime filters decide whether a member is tradable now.
# DOCN's temporary lifecycle-preservation membership ended 2026-10-26 after
# its SMA position was confirmed flat and terminal; the list is exactly 100.
# See docs/sma-watchlist-selection.md.
SMA_WATCHLIST_RULE_VERSION = "sma_watchlist_v3_durable_liquid_pool"
SMA_TARGET_POOL_SIZE = 100
SMA_WATCHLIST = [
    "MU", "NVDA", "SNDK", "AAPL", "TSLA", "MSFT", "AMD", "META", "INTC", "AMZN",
    "AVGO", "GOOG", "PLTR", "MRVL", "TSM", "NBIS", "ORCL", "DELL", "STX", "BE",
    "AMAT", "WDC", "CRM", "LLY", "LRCX", "MRNA", "NFLX", "WMT", "CRWV", "JPM",
    "V", "ASML", "NOW", "GEV", "XOM", "CAT", "PANW", "BRK.B", "CSCO", "HOOD",
    "CRWD", "QCOM", "APP", "GS", "BAC", "COHR", "KLAC", "UNH", "COST", "TXN",
    "JNJ", "IREN", "CVX", "SMCI", "COIN", "GLW", "MA", "SNOW", "IBM", "VRT",
    "MRK", "KO", "SHOP", "ADI", "UBER", "CRDO", "GE", "HD", "ADBE", "RKLB",
    "BA", "MCD", "C", "ALAB", "TMO", "BKNG", "INTU", "PG", "ABBV", "ANET",
    "T", "WFC", "CRCL", "AMGN", "ISRG", "HPE", "AAOI", "VLO", "TER", "PEP",
    "NU", "NKE", "NET", "DDOG", "VZ", "TJX", "MS", "RDDT", "AAL", "ACN",
]
# RSI Reversion — 50-name durable-company opportunity pool promoted from the
# 2026-09-09 v3 SIP scan, corrected 2026-09-20 for the previously unresolved
# BRK.B provider symbol. Selection uses price, dollar liquidity, company size,
# and affirmative solvency; technical state and historical RSI outcomes are
# reference-only. Sector concentration is accepted. GOOG is the required
# Alphabet share class; GOOGL is forbidden by the scanner contract.
#
# The temporary BAC lifecycle-preservation member was removed on 2026-10-05
# after its RSI position was confirmed flat and terminal. The active list is
# now exactly the ranked 50.
RSI_WATCHLIST = [
    "MU", "NVDA", "SNDK", "AAPL", "TSLA", "MSFT", "AMD", "META", "INTC",
    "AMZN", "AVGO", "GOOG", "PLTR", "MRVL", "TSM", "NBIS", "ORCL", "AMAT",
    "STX", "WDC", "BE", "DELL", "LRCX", "LLY", "ASML", "CRM", "NFLX",
    "WMT", "V", "JPM", "GEV", "CAT", "NOW", "CRWV", "KLAC", "APP", "CSCO",
    "MRNA", "PANW", "HOOD", "XOM", "BRK.B", "IBM", "QCOM", "UNH", "GS",
    "GLW", "COST", "TXN", "CRWD",
]
# Legacy/reference RSI macro-gate tolerance used by the historical
# `scripts/rsi_filter_variant_backtest.py` SPY50 study. The active RSI3
# quick-exit production slot does not use a SPY50 gate.
RSI_SPY50_TOLERANCE_PCT = 0.01

# Active equity RSI Reversion production parameters. Keep production,
# research scripts, and envelope builders pointed at this single source so
# paper evidence is gathered from the same strategy the bot trades.
RSI_REVERSION_PARAMS: dict[str, int | float | str | None] = {
    "period": 3,
    "oversold": 15.0,
    "overbought": 70.0,
    "entry_mode": "level_below",
    "exit_sma_window": 5,
    "quick_exit_rsi": 55.0,
}
# Bollinger Squeeze (TTM-style volatility breakout) — IMPLEMENTED BUT NOT
# ACTIVE. Cross-universe research (docs/bollinger_squeeze_universe_research.md)
# concluded sector ETFs are the optimal universe (Sharpe +0.22, MeanDD -7.7%
# over 4y) — far better than the original AI/BigTech thesis which produced a
# negative Sharpe. The strategy is parked in a "ready to activate" state:
# this watchlist + the strategy code are correct for eventual deployment.
#
# To activate later: add a third StrategySlot in forward_test.py wired with
#   BollingerSqueeze(bb_length=10, kc_length=10, min_squeeze_bars=6, roc_lookback=5,
#                    edge_filter=BollingerSqueezeEdgeFilter())
# and decide a sleeve weight (the strategy is a low-DD diversifier, not a
# return generator — keep weight small).
BOLLINGER_WATCHLIST = [
    "XLF",   # Financials
    "XLE",   # Energy
    "XLU",   # Utilities
    "XLV",   # Healthcare
    "XLI",   # Industrials
    "XLK",   # Technology
    "XLP",   # Consumer Staples
    "XLY",   # Consumer Discretionary
    "XLB",   # Materials
    "XLRE",  # Real Estate
    "XLC",   # Communications
]
# Donchian Breakout (Turtle System 1) — IMPLEMENTED.
# 2026-09-19 durable-liquidity refresh (`donchian_watchlist_v1`), corrected
# 2026-09-20 for the shared profitability-row parser: the first 100
# promotion-grade candidates from the delayed-SIP report, ordered by
# 50-day average dollar volume. Membership uses price, liquidity, company
# size, and affirmative solvency only. Trend state and historical Donchian
# outcomes do not include, exclude, or rank a company. SPCX's temporary
# lifecycle-preservation membership ended 2026-10-26 after its Donchian
# position was confirmed flat and terminal; the list is exactly 100.
# See docs/donchian-watchlist-selection.md.
DONCHIAN_WATCHLIST_RULE_VERSION = "donchian_watchlist_v1_durable_liquid_pool"
DONCHIAN_TARGET_POOL_SIZE = 100
DONCHIAN_ENTRY_WINDOW = 30
DONCHIAN_EXIT_WINDOW = 15
DONCHIAN_WATCHLIST = [
    "MU", "NVDA", "SNDK", "AAPL", "MSFT", "TSLA", "AMD", "META", "INTC", "AMZN",
    "AVGO", "GOOG", "PLTR", "MRVL", "TSM", "NBIS", "ORCL", "STX", "DELL", "AMAT",
    "BE", "WDC", "CRM", "LLY", "LRCX", "NFLX", "ASML", "WMT", "JPM", "V",
    "CRWV", "MRNA", "GEV", "NOW", "CAT", "XOM", "HOOD", "PANW", "CSCO", "BRK.B",
    "APP",
    "QCOM", "CRWD", "GS", "KLAC", "UNH", "BAC", "IBM", "COHR", "JNJ", "COST",
    "TXN", "IREN", "CVX", "GLW", "MA", "SMCI", "COIN", "SNOW", "VRT", "C",
    "MRK", "ADI", "KO", "GE", "UBER", "ADBE", "CRDO", "RKLB", "INTU", "PG",
    "HD", "ALAB", "ABBV", "WFC", "T", "SHOP", "BA", "ANET", "TMO", "MCD",
    "NU", "BKNG", "ISRG", "CRCL", "AAL", "AAOI", "HPE", "TER", "MS", "AMGN",
    "PEP", "DDOG", "VZ", "ABT", "ACN", "RDDT", "PATH", "SOFI", "NET",
]
# Full engine universe — union of all lists; preserves paper-run continuity.
#
# The runtime and post-mortem paths resolve sector ETFs through SectorResolver's
# persistent metadata cache. Manual overrides belong in SYMBOL_SECTOR_OVERRIDES;
# broad generated watchlists must not require one hand-maintained map entry per
# company.
WATCHLIST = list(dict.fromkeys(
    SMA_WATCHLIST + RSI_WATCHLIST + BOLLINGER_WATCHLIST + DONCHIAN_WATCHLIST
))

# ── Per-strategy dashboard metadata ─────────────────────────────────────────
# Maps strategy_name → watchlist and allowed market regimes.
# Add a new strategy here (one entry) and the dashboard picks it up automatically.
STRATEGY_WATCHLISTS: dict[str, list[str]] = {
    "sma_crossover":      SMA_WATCHLIST,
    "rsi_reversion":      RSI_WATCHLIST,
    "bollinger_squeeze":  BOLLINGER_WATCHLIST,
    "donchian_breakout":  DONCHIAN_WATCHLIST,
    "spy_options_reversion": ["SPY"],
    # Kept in sync with CREDIT_SPREAD_INSTRUMENTS (defined later in this file);
    # a validation check below asserts the two never drift apart.
    "credit_spread": ["SPY", "QQQ"],
}
REGIME_MAX_CONSECUTIVE_FAILURES: int = 3

# ── Sector Momentum Gauge ──────────────────────────────────────────────────
# Normalized sector label → sector ETF ticker.  Used by SectorMomentumGauge
# to compute per-sector heat scores (HOT / NEUTRAL / COLD).
# Manual sector overrides — take precedence over yfinance/cache.
# Use for GICS reclassifications that don't match trading behaviour
# (e.g. Alphabet and Meta moved to Communication Services in 2018 but
# trade as technology names).
SYMBOL_SECTOR_OVERRIDES: dict[str, str] = {
    "GOOG":  "technology",
    "GOOGL": "technology",
    "META":  "technology",
    "IREN":  "technology",   # AI cloud services (Microsoft $9.7B contract); yfinance maps to financials via legacy Bitcoin mining SIC
    "AMZN":  "technology",   # AWS + AI cloud dominate revenue and valuation; GICS maps to Consumer Discretionary
    "TSLA":  "technology",   # AI, autonomous driving, software-defined vehicle; GICS maps to Consumer Discretionary
}

# Provider classifications are durable but not permanent. Refresh at most ten
# missing/stale symbols per startup so GICS/provider corrections converge without
# turning a bot restart into an unbounded Yahoo metadata sweep. Legacy cache rows
# have no fetched_at provenance and therefore migrate through this same budget.
SECTOR_CACHE_MAX_AGE_DAYS: int = 90
SECTOR_CACHE_REFRESH_LIMIT: int = 10

SECTOR_ETFS: dict[str, str] = {
    "technology":     "XLK",
    "semiconductors": "SMH",
    "financials":     "XLF",
    "energy":         "XLE",
    "utilities":      "XLU",
    "healthcare":     "XLV",
    "industrials":    "XLI",
    "staples":        "XLP",
    "discretionary":  "XLY",
    "materials":      "XLB",
    "real_estate":    "XLRE",
    "communications": "XLC",
}

# Smoothing window (in days) for sector momentum scores to prevent flip-flopping.
# 5 days provides a good balance of responsiveness and stability (reduces noise by >50%).
SECTOR_MOMENTUM_SMOOTH_WINDOW: int = 5


STRATEGY_ALLOWED_REGIMES: dict[str, set[str]] = {
    "sma_crossover":     {"TRENDING", "RANGING"},
    # Dashboard/config consumers represent RSI's live allowed_regimes=None as
    # every named regime. The engine slot remains the source of trading truth.
    "rsi_reversion":     {"TRENDING", "RANGING", "VOLATILE", "BEAR"},
    # Squeeze fires best after compression breaks (TRENDING) or during it (RANGING).
    "bollinger_squeeze": {"TRENDING", "RANGING"},
    # BEAR-only exclusion — changed from TRENDING-only on 2026-08-18 (`11.59`).
    #
    # The original rationale, "Donchian whipsaws hard in RANGING regimes (every
    # 20-day high gets faded), academic literature is unanimous", was MEASURED
    # AND REFUTED for this universe. Raw-signal trades bucketed by SPY regime
    # at entry, SIP 2016-11→2026-08, ai_bigtech: TRENDING mean R 0.71,
    # RANGING 0.71 (higher win rate), VOLATILE 0.72, BEAR 0.63.
    #
    # BEAR stays blocked because that is the gate's one measured value: 2022
    # was -47.8R ungated against -9.1R under TRENDING-only. The pre-registered
    # test of this exact change passed all three criteria (2022 -16.1R against
    # a -20.0R bar; return +41.0% vs +27.4%; maxDD -15.9% vs -15.0%), and the
    # BEAR-only arm beat TRENDING-only in 9 of 11 years while beating the
    # UNGATED arm in both bad years.
    #
    # Accepted costs, recorded so they are not rediscovered as surprises:
    # 2022 worsens -9.1R → -16.1R, 2026 worsens +60.3R → +51.3R, and entries
    # rise ~40% (714 → 997 in the model), which raises concurrency toward the
    # existing hard_max_positions=8 ceiling. `11.60` (correlated-entry heat
    # cap) tracks that; the count cap is the interim control.
    #
    # Paper-mode change. Reverting is this one line.
    # See docs/donchian_regime_gate_investigation.md.
    "donchian_breakout": {"TRENDING", "RANGING", "VOLATILE"},
    "spy_options_reversion": {"TRENDING", "RANGING"},
    # Credit spreads sell premium — never in BEAR or VOLATILE (a vol spike
    # is exactly when defined-risk shorts hit max loss). See design doc §3.
    "credit_spread": {"TRENDING", "RANGING"},
    # Leveraged trend owns its benchmark-specific SMA200 regime. A second
    # account-wide SPY regime gate would incorrectly suppress QQQ/XLK/SOXX
    # signals and add noise to the deliberately slow state machine.
    "leveraged_trend": {"TRENDING", "RANGING", "VOLATILE", "BEAR"},
}

# Strategy graduation identity. Increment a strategy's human-readable version
# when its trading logic or intended behavior changes. The runtime also stamps
# an automatic configuration hash, so a forgotten version bump cannot silently
# merge unlike trades into one evidence cohort. These versions begin tracking
# at deployment of the graduation report; they do not relabel older history.
STRATEGY_VERSIONS: dict[str, str] = {
    "sma_crossover": "1.0",
    "rsi_reversion": "1.1",
    "donchian_breakout": "1.0",
    "leveraged_trend": "1.0",
    "spy_options_reversion": "1.0",
    "credit_spread": "1.0",
}

# ── Capital allocation (Immediate allocator enhancements) ───────────────────
# The allocator works on deployable capital:
#   deployable_capital = equity × MAX_GROSS_EXPOSURE_PCT
#
# Strategy sizing remains risk-first in RiskManager. The allocator supplies
# only strategy-level ceilings:
#   - target_pct: baseline share of deployable capital
#   - pool type: shared equity pool or isolated options vault
#   - priority: lower number gets first access when capital is scarce
#   - hard_max_positions: count-based safety ceiling only
#   - max_position_pct_of_sleeve: concentration cap for one trade
#
# Example at $100k equity and 80% deployable gross:
#   deployable capital = $80,000
#   SMA target budget  = $80,000 × 0.25 = $20,000
#   40% concentration  = $8,000 max notional in one SMA position
#
# Equity strategies may stretch up to 115% of target while total deployable
# utilization remains below 80%, borrowing only from idle equity-pool capital.
CAPITAL_POOLS: dict[str, float] = {
    "equity": 0.85,
    "isolated_options": 0.15,
}

# Paper strategy switch. Keep the isolated-options pool fully allocated when
# credit spreads are off; the released 10% goes to SPY options reversion.
CREDIT_SPREAD_PAPER_ENABLED: bool = False

STRATEGY_ALLOCATIONS: dict[str, dict] = {
    # `risk_per_trade_pct` (11.48, accepted 2026-07-13): per-strategy
    # risk-to-stop target as a fraction of account equity. Derived so the
    # risk rule — not the notional caps — decides normal position size:
    #   T ≤ per_position_cap% × 2 × ATR%₁₀ (calm end of the watchlist).
    # Values from measured SIP ATR14 distributions on 2026-07-13; re-derive
    # on watchlist changes or major vol-regime shifts per
    # docs/allocator_risk_target_reconciliation.md §9. MAX_POSITION_PCT
    # remains the global hard ceiling above these.
    "sma_crossover": {
        "target_pct": 0.25,
        "type": "equity",
        "priority": 3,
        "can_stretch": True,
        "hard_max_positions": 8,
        "max_position_pct_of_sleeve": 0.40,
        # 0.60% target. Coverage depends on the current watchlist and sleeve
        # cap; the refresh report recomputes cap clipping. A cap-clipped trade
        # deliberately carries less than target risk.
        "risk_per_trade_pct": 0.006,
    },
    "rsi_reversion": {
        "target_pct": 0.20,
        "type": "equity",
        "priority": 1,
        "can_stretch": True,
        "hard_max_positions": 8,
        "max_position_pct_of_sleeve": 0.40,
        # Coverage depends on the current watchlist and sleeve cap. The
        # refresh report recomputes it; cap clipping only reduces risk.
        "risk_per_trade_pct": 0.0025,
    },
    "donchian_breakout": {
        "target_pct": 0.15,
        "type": "equity",
        "priority": 2,
        "can_stretch": True,
        "hard_max_positions": 8,
        "max_position_pct_of_sleeve": 0.40,
        # 0.40% target; the 2026-09-19 durable-liquidity refresh found that
        # ATR14/close must be >=4.17% to bind under the current 15% sleeve and
        # baseline concentration cap. Calmer names clip safely below target.
        "risk_per_trade_pct": 0.004,
    },
    # Paper-only leveraged-index sleeve: 25% of deployable capital = 20% of
    # account equity at the 80% gross ceiling. Four equal pair slots request
    # 5% of account equity each and cannot stretch. This is a correlated
    # sleeve, so per-position concentration is fixed at one quarter.
    "leveraged_trend": {
        "target_pct": 0.25,
        "type": "equity",
        "priority": 5,
        "can_stretch": False,
        "hard_max_positions": 4,
        "max_position_pct_of_sleeve": 0.25,
    },
    "spy_options_reversion": {
        "target_pct": 0.05 if CREDIT_SPREAD_PAPER_ENABLED else 0.15,
        "type": "isolated",
        "priority": 0,
        "can_stretch": False,
        "hard_max_positions": 1,
        "max_position_pct_of_sleeve": 1.00,
    },
}

if CREDIT_SPREAD_PAPER_ENABLED:
    # Shared, defined-risk sleeve across SPY and QQQ; never stretches.
    STRATEGY_ALLOCATIONS["credit_spread"] = {
        "target_pct": 0.10,
        "type": "isolated",
        "priority": 4,
        "can_stretch": False,
        "hard_max_positions": 2,  # 11.57: one per instrument
        "max_position_pct_of_sleeve": 0.40,
    }

# ── Correlated-entry heat cap (PLAN 11.60) ──────────────────────────────────
# "Heat" is total open risk carried at once: the sum, across a sleeve's open
# positions and its resting entry reservations, of what would be lost if every
# one resolved at its stop. Breakout entries fire market-wide together, so they
# are not independent bets — see docs/correlated_entry_heat_cap_design.md.
#
# Denominated in ACCOUNT EQUITY, not sleeve budget: per-trade risk already is
# (`equity x risk_per_trade_pct`), and a sleeve budget stretches when other
# sleeves are idle. Capital can stretch; risk appetite should not.
#
# Opt-in per strategy. A strategy without an entry is unconstrained by heat
# (still bounded by its sleeve budget and hard_max_positions). SMA crossover is
# deliberately absent: its entries are individually-timed MA crosses that do
# not arrive in bursts.
#
# STRATEGY_HEAT_CAP_ENFORCED=False ships this OBSERVATION-ONLY: heat is
# computed and every would-be refusal is logged, but nothing is blocked. Same
# posture as PAPER_STRATEGY_DRAWDOWN_GATE_ENABLED, and for the same reason —
# accumulate evidence on what the level costs before it costs a trade. The
# level below was pre-registered before any measurement run; changing it is a
# recorded policy decision, not a backtest output.
STRATEGY_MAX_OPEN_HEAT_PCT: dict[str, float] = {
    "donchian_breakout": 0.016,   # 4R at the 0.40% per-trade risk target
}
STRATEGY_HEAT_CAP_ENFORCED: bool = False

ALLOCATOR_STRETCH_UTILIZATION_THRESHOLD = 0.80
ALLOCATOR_DEFAULT_STRETCH_PCT = 0.15
MIN_TRADE_NOTIONAL = 100.0      # Reject entries if sleeve available < this

# Derived: strategy → risk_per_trade_pct for RiskManager sizing (11.48).
# Strategies without the key (options, credit spread — own sizing paths)
# fall back to MAX_POSITION_PCT inside RiskManager.
STRATEGY_RISK_PER_TRADE_PCT: dict[str, float] = {
    name: cfg["risk_per_trade_pct"]
    for name, cfg in STRATEGY_ALLOCATIONS.items()
    if "risk_per_trade_pct" in cfg
}
# Fail loudly at import if a target is outside (0, MAX_POSITION_PCT) —
# a target above the global ceiling would silently re-invert the
# risk-vs-caps binding order that 11.48 exists to fix. (MAX_POSITION_PCT
# is defined in the risk-settings block below; validation runs there.)

# Strategy Health monitor (PLAN 11.10) — per-strategy minimum trade
# count before the EdgeAssessor can emit a CONCLUSIVE verdict. Below
# half this value the verdict is INSUFFICIENT; between half and the
# floor it is INDICATIVE; at or above the floor the verdict can be
# CONCLUSIVE (and the silent-killer alarm becomes possible).
#
# Calibration philosophy (re-anchored 2026-06): floors target
# "CONCLUSIVE reachable within ~6 months of live operation" against
# observed paper cadence, not "ideal sample size for statistical
# confidence." The latter framing produced floors of 30–50 that were
# unreachable inside multi-year windows for slow strategies (SMA
# closed ~17 trades/year in paper, RSI ~0–6/year because of heavy
# gating). The trade-off is explicit: lower floors weaken per-verdict
# statistical power, but they make INDICATIVE/CONCLUSIVE bands a
# usable operator signal instead of dead code. MinTRL-based rigorous
# replacement remains follow-up §F1.
#
# rsi_reversion stays the lowest (8) because its prior tight filter stack
# produced observed multi-month zero-trade stretches. The active RSI3
# quick-exit experiment should trade more often, but the lower floor remains
# appropriate until paper evidence proves its realized cadence.
#
# See docs/strategy_health_design.md §8.
STRATEGY_MIN_TRADES_FOR_VERDICT: dict[str, int] = {
    "sma_crossover": 25,
    "rsi_reversion": 8,
    "donchian_breakout": 25,
    "spy_options_reversion": 15,
    "credit_spread": 25,
}

# Sleeve-drawdown gate — minimum closed trades a strategy must have before
# its allocator-level drawdown check (HWM−running vs target_budget × threshold)
# is allowed to halt new entries. With too few trades the check is noise,
# not signal: any single bad trade — buggy code, atypical market, ordinary
# variance — produces an indefinite lockout that doesn't reflect the
# strategy's true behavior.
#
# Motivating case (2026-06-10): the `spy_options_reversion` sleeve had
# exactly ONE round trip on record (entry 2026-05-28, exit 2026-06-05 with
# −$1,269 realized P&L). That trade was executed against the legacy fixed
# stop and the still-in-flight trailing-stop migration (PR #46 hardening
# landed 2026-06-05 but the exit fired before it). The sleeve-drawdown
# gate locked the strategy out of new entries indefinitely based on that
# single, code-bug-tainted data point. The lockout would persist until a
# real win offset the historical loss, but the gate itself prevented
# accumulating any new trades to either confirm a real drawdown or to
# work the strategy back to its HWM. Classic chicken-and-egg.
#
# Floors mirror STRATEGY_MIN_TRADES_FOR_VERDICT (above) because the
# conceptual question is identical: "how many trades do we need before we
# trust this strategy's realized P&L as a verdict?" Paper development defaults
# to observation-only at every sample size so strategies can accumulate tuning
# evidence. Set PAPER_STRATEGY_DRAWDOWN_GATE_ENABLED=true only when a mature
# paper strategy should use the normal gate after its floor. Live keeps its
# normal gate at the floor and catastrophic below-floor backstop. Daily-loss /
# hard-dollar cap kill switches remain active in both modes.
#
# The default for strategies not in the map is high (10) to ensure new
# strategies aren't gated out on their first bad day. Adjust per-strategy
# overrides when calibration data exists.
STRATEGY_MIN_TRADES_FOR_DRAWDOWN_GATE: dict[str, int] = {
    "sma_crossover": 25,
    "rsi_reversion": 8,
    "donchian_breakout": 25,
    "spy_options_reversion": 15,
    "credit_spread": 25,
}
STRATEGY_DEFAULT_MIN_TRADES_FOR_DRAWDOWN_GATE: int = 10

# Paper-development policy: report the normal-threshold drawdown condition in
# state snapshots but do not block new entries. This is intentionally
# configurable so mature paper strategies can opt into the normal post-floor
# gate without weakening any live safeguard.
PAPER_STRATEGY_DRAWDOWN_GATE_ENABLED: bool = (
    os.getenv("PAPER_STRATEGY_DRAWDOWN_GATE_ENABLED", "false").lower()
    in ("true", "1", "yes")
)

# Live-only catastrophic drawdown threshold (PR #74 review). In paper mode,
# the sleeve drawdown remains observational by default. In live mode, sample
# size must not disable protection entirely: below the floor, this backstop
# blocks entries after a severe HWM drawdown. Once the floor is reached, the
# normal STRATEGY_SLEEVE_DD_THRESHOLD applies.
STRATEGY_CATASTROPHIC_DRAWDOWN_THRESHOLD: float = 0.35

# Strategy Health monitor (PLAN 11.10f) — feature flag for the
# engine's lifecycle-counter emissions. Defaults True (ship with
# observability on) but the operator can flip to False as an instant
# revert if any unexpected behavior is observed. The flag gates the
# ENTIRE counter emission/flush path — when disabled, no DB writes
# happen and the trading loop behavior is bit-identical to pre-11.10f.
#
# Per the v1 invariant (design §1.2), counter writes are observability
# only and wrapped in try/except: a write failure logs a warning and
# continues; it never raises into the trading loop. The flag is
# additional belt-and-suspenders defense for instant revert without
# code changes.
#
# Removal target: after 4-8 weeks of clean paper operation, the flag
# is removed in a follow-up PR. Tracked in the design doc as
# intentionally temporary scaffolding.
HEALTH_COUNTERS_ENABLED = True

# Strategy-level high-water-mark drawdown gate (SleeveAllocator).
# In live mode, if a strategy's cumulative realized P&L drops more than this
# fraction below its peak (HWM), new entries for that strategy are paused until
# P&L recovers. Default paper mode reports the same breach without pausing
# entries; set PAPER_STRATEGY_DRAWDOWN_GATE_ENABLED=true to enable the normal
# post-floor paper gate. Set this threshold to 0.0 to disable the sleeve gate
# in every mode. Exits are never blocked.
#   Example at $100k equity, Donchian weight 0.25:
#   sleeve budget = $100k × 0.80 × 0.25 = $20k
#   gate fires when realized PnL < HWM − 0.15 × $20k = HWM − $3k
STRATEGY_SLEEVE_DD_THRESHOLD = 0.15

# ── Credit spread strategy (Phase 11.29) ─────────────────────────────────────
# Per-instrument config for the underlying-agnostic bull put credit spread
# strategy. v1 ships SPY + QQQ (both ETFs, both use VIX as the IV proxy).
# IWM, single names, and leveraged ETFs are deferred — see
# docs/credit_spread_strategy.md §15.
#
# Strategy LOGIC is hardcoded; only the thresholds below are configurable.
# Every instrument block must define all _REQUIRED_CREDIT_SPREAD_KEYS — a
# missing key fails loudly at import (see the validation loop below) rather
# than silently at first trade.
#
# min_credit_pct_of_width is 0.13, not the design doc's 0.25 default: the
# 11.28 merge gate showed real ~17Δ $10-wide SPY put spreads collect only
# ~13–15% of width. 0.25 would reject nearly every spread. Revisit during
# the paper-watch follow-up.
#
# THROTTLED TO ONE CONCURRENT SPREAD (2026-08-09, PLAN 11.57). The picker
# labels strikes with a Black-Scholes delta computed from (a) the prior
# session's close, while pricing the same strikes against live quotes, and
# (b) sigma = VIX/100 for both underlyings. On SPY the two errors cancel
# (net ~+0.01Δ); on QQQ they compound (~+0.10Δ), so QQQ has been selling
# roughly double its 0.12 target delta. Both instruments stay eligible —
# the whole point of the throttle is to keep collecting logged evidence,
# especially on QQQ where the bias lives — but only one spread may be open
# at a time while that evidence accumulates.
# Restore to 3 / 3 / 8 once the pick-time instrumentation confirms the
# realised short delta tracks the configured target.
CREDIT_SPREAD_INSTRUMENTS: dict[str, dict] = {
    "SPY": {
        # Entry
        "short_leg_delta": 0.17,
        "spread_width": 10,
        "dte_min": 30,
        "dte_max": 45,
        "trend_sma_buffer_pct": 0.00,
        "iv_proxy_source": "vix",
        "min_iv_proxy": 14,                 # VIX index points
        "min_credit_pct_of_width": 0.13,
        # Position management
        "max_concurrent_positions": 1,      # 11.57 throttle (was 3); global cap allows 1 each
        "max_per_expiration": 1,
        "min_dte_gap_between_opens": 7,
        # Exits
        "profit_target_pct": 0.50,
        "stop_loss_multiple": 2.0,
        "time_stop_dte": 21,
        "exit_on_short_strike_breach": True,
        "limit_timeout_seconds": 30,
        # Earnings (ETF — no earnings; meaningful only for single names)
        "earnings_blackout_days": 0,
    },
    "QQQ": {
        # 0.17 → 0.12 (PR #80, 2026-07-09) → 0.17 (11.57, 2026-08-09).
        # Returning to 0.17 is NOT a revert of PR #80. The number is a
        # label for "whatever strike my model calls a 17% chance", so it
        # points somewhere different once the model is fixed:
        #   0.17 measured with VIX  → ~0.6–0.8σ of real cushion (what lost)
        #   0.17 measured with VXN  → ~0.95σ  (comparable to SPY's 1.09σ)
        # And 0.12 against the corrected proxy targets ~1.17σ, which the
        # ten real fills extrapolate to ~10.7% of width — below the 13%
        # min_credit_pct_of_width floor, i.e. permanently idle. Safe and
        # silent teaches nothing.
        # HYPOTHESIS, not a settled value: the extrapolation runs past the
        # observed 0.38–0.79σ range. Prediction to check against the first
        # few `credit_spread_pick` events — cushion ~0.95σ, credit ~13%.
        "short_leg_delta": 0.17,
        "spread_width": 15,                 # higher price → wider strikes
        "dte_min": 30,
        "dte_max": 45,
        "trend_sma_buffer_pct": 0.01,
        # 11.57: was "vix" on the assumption that QQQ tracks SPX closely
        # enough. The ten live QQQ spreads disproved it — QQQ realized vol
        # ran 16%→30% across them while VIX FELL 18.4→15.0, so the picker's
        # risk numbers moved opposite to the risk. Measured on those trades,
        # QQQ sold 4.61% OTM against SPY's 4.44% — nearly the same distance
        # — but only 0.55 sigma of cushion against SPY's 1.09, because QQQ's
        # own vol was 23.0% against SPY's 10.6%.
        "iv_proxy_source": "vxn",
        # Rescaled with the source. 14 was a VIX level; VXN averaged 1.24x
        # VIX over 2016-2026, so 17 preserves the original intent (only sell
        # premium when there is enough of it) rather than loosening the gate.
        "min_iv_proxy": 17,
        "min_credit_pct_of_width": 0.13,
        "max_concurrent_positions": 1,      # 11.57 throttle (was 3); global cap allows 1 each
        "max_per_expiration": 1,
        "min_dte_gap_between_opens": 7,
        "profit_target_pct": 0.50,
        "stop_loss_multiple": 2.0,
        "time_stop_dte": 21,
        "exit_on_short_strike_breach": True,
        "limit_timeout_seconds": 30,
        "earnings_blackout_days": 0,
    },
}

# Every CREDIT_SPREAD_INSTRUMENTS block must define exactly these keys.
_REQUIRED_CREDIT_SPREAD_KEYS: frozenset[str] = frozenset({
    "short_leg_delta", "spread_width", "dte_min", "dte_max", "trend_sma_buffer_pct",
    "iv_proxy_source", "min_iv_proxy", "min_credit_pct_of_width",
    "max_concurrent_positions", "max_per_expiration", "min_dte_gap_between_opens",
    "profit_target_pct", "stop_loss_multiple", "time_stop_dte",
    "exit_on_short_strike_breach", "limit_timeout_seconds", "earnings_blackout_days",
})

for _cs_symbol, _cs_cfg in CREDIT_SPREAD_INSTRUMENTS.items():
    _cs_missing = _REQUIRED_CREDIT_SPREAD_KEYS - _cs_cfg.keys()
    _cs_extra = _cs_cfg.keys() - _REQUIRED_CREDIT_SPREAD_KEYS
    if _cs_missing:
        raise ValueError(
            f"CREDIT_SPREAD_INSTRUMENTS['{_cs_symbol}'] is missing required "
            f"key(s): {sorted(_cs_missing)}"
        )
    if _cs_extra:
        raise ValueError(
            f"CREDIT_SPREAD_INSTRUMENTS['{_cs_symbol}'] has unknown key(s): "
            f"{sorted(_cs_extra)}"
        )

# STRATEGY_WATCHLISTS["credit_spread"] is hardcoded above (it precedes this
# block in the file); assert it never drifts from CREDIT_SPREAD_INSTRUMENTS.
if set(STRATEGY_WATCHLISTS["credit_spread"]) != set(CREDIT_SPREAD_INSTRUMENTS):
    raise ValueError(
        "STRATEGY_WATCHLISTS['credit_spread'] "
        f"{sorted(STRATEGY_WATCHLISTS['credit_spread'])} does not match "
        f"CREDIT_SPREAD_INSTRUMENTS keys {sorted(CREDIT_SPREAD_INSTRUMENTS)}"
    )

# Shared sleeve: all credit-spread instances draw from one budget. The
# allocator wiring (STRATEGY_ALLOCATIONS entry, pool rebalance) lands with
# the engine integration in PR 3b — these constants are config-only here.
CREDIT_SPREAD_SLEEVE_BUDGET_PCT = 0.10
# Global cap across ALL credit-spread instances combined — the safety net
# for a correlated drawdown where every instrument's own cap is full.
# Held at 2 by the 11.57 throttle (was 8; briefly 1). With per-instance
# caps of 1 this is exactly ONE OPEN SPREAD PER INSTRUMENT.
#
# It was 1 while the delta bias was being diagnosed. That made SPY and QQQ
# compete for a single slot, and whichever fired first blocked the other —
# which defeats the purpose now that each instrument is testing a different
# question. SPY is the one that works and still has only 3 closed trades;
# QQQ is running the 0.17Δ-against-VXN hypothesis. Sharing one slot would
# starve both. Raised to 2 so they accumulate evidence independently.
#
# Must stay equal to STRATEGY_ALLOCATIONS["credit_spread"]["hard_max_positions"]
# — asserted below.
MAX_TOTAL_CONCURRENT_CREDIT_SPREADS = 2

# The allocator's hard cap and the strategy's global cap are two independent
# reads of the same intent; a silent divergence would let the allocator fund
# spreads the strategy refuses to open (or the reverse). Documentation that
# "these match" rots, so assert it at import.
if CREDIT_SPREAD_PAPER_ENABLED and (
    STRATEGY_ALLOCATIONS["credit_spread"]["hard_max_positions"]
    != MAX_TOTAL_CONCURRENT_CREDIT_SPREADS
):
    raise ValueError(
        "credit_spread concurrency caps disagree: "
        f"STRATEGY_ALLOCATIONS hard_max_positions="
        f"{STRATEGY_ALLOCATIONS['credit_spread']['hard_max_positions']} vs "
        f"MAX_TOTAL_CONCURRENT_CREDIT_SPREADS={MAX_TOTAL_CONCURRENT_CREDIT_SPREADS}"
    )

# Composite weights for utils.options_ranker.rank_put_spread_candidates.
# Mirrors the ranker module's defaults; here so the values are reviewable
# alongside the rest of the credit-spread config.
CREDIT_SPREAD_RANKER_WEIGHTS: dict[str, float] = {
    "delta": 0.40,
    "credit": 0.30,
    "spread_quality": 0.20,
    "dte": 0.10,
}

# ── Risk settings (Phase 6) ──────────────────────────────────────────────────
# Position sizing
MAX_POSITION_PCT = 0.02         # Global hard ceiling on risk-to-stop per trade.
                                # Per-strategy targets in STRATEGY_RISK_PER_TRADE_PCT
                                # (11.48) do the normal sizing beneath this ceiling.
MAX_POSITION_NOTIONAL_PCT = 0.10 # Global per-position cap; allocator adds strategy-level caps

# 11.48 validation — deferred from the STRATEGY_ALLOCATIONS block because
# MAX_POSITION_PCT is defined here. A per-strategy target at or above the
# global ceiling would silently hand sizing back to the notional caps.
_bad_risk_targets = {
    name: pct
    for name, pct in STRATEGY_RISK_PER_TRADE_PCT.items()
    if not (0 < pct < MAX_POSITION_PCT)
}
if _bad_risk_targets:
    raise ValueError(
        f"risk_per_trade_pct must be in (0, MAX_POSITION_PCT={MAX_POSITION_PCT}); "
        f"violations: {_bad_risk_targets}"
    )
del _bad_risk_targets
MAX_OPEN_POSITIONS = 30         # Global cap; per-strategy limit enforced by sleeve
MAX_GROSS_EXPOSURE_PCT = 0.80   # 80% of equity tradeable across all strategies

# Stop-loss
ATR_STOP_MULTIPLIER = 2.0       # Stop = entry - k * ATR (long); always defined pre-entry

# Daily kill switch (account drawdown)
MAX_DAILY_LOSS_PCT = 0.05       # Halt entries when equity is >=5% below Alpaca prior-day close (session-start fallback). Evaluated every cycle; re-arms on baseline rollover.

# Loss-streak cooldown (per strategy)
LOSS_STREAK_THRESHOLD = 3       # Disable strategy after N consecutive losing trades
LOSS_STREAK_COOLDOWN_HOURS = 24 # ... for this many hours

# Broker-error-streak kill switch
BROKER_ERROR_STREAK_THRESHOLD = 5    # Halt all trading if N broker errors ...
BROKER_ERROR_WINDOW_SECONDS = 300    # ... within this rolling window (5 min)

# Slippage-drift kill switch
SLIPPAGE_DRIFT_MIN_SAMPLES = 10      # Need at least this many fills before judging
SLIPPAGE_DRIFT_MULTIPLIER = 3.0      # Halt if mean realized slippage > k * mean modeled
# Enable the slippage-drift kill switch. Disabled by default during paper trading
# because modeled slippage has not yet been calibrated against real fills.
# Enable once you have enough paper fills to validate the threshold (≥ min_samples).
# Must be True before going live (Phase 10).
SLIPPAGE_DRIFT_ENABLED = False
# ── Live-trading safety overrides (Phase 10.G) ──────────────────────────────
# Scale calculated position sizes to this fraction when LIVE_TRADING=True.
# Default 0.25 = start live at 25% of the paper-tested size.
# Raise to 1.0 once you are confident in live execution quality.
LIVE_SIZE_MULTIPLIER: float = float(os.getenv("LIVE_SIZE_MULTIPLIER", "0.25"))

# Dry-run mode: log order decisions but do not submit to the broker.
# Useful for verifying the live environment before committing real capital.
# Set DRY_RUN=true in the environment; never rely on code-level default alone.
DRY_RUN: bool = os.getenv("DRY_RUN", "false").lower() in ("true", "1", "yes")

# Fractional share sizing (Phase 10.G6).
# When True: market orders use round(notional/price, 2) instead of floor(),
# and the broker submits a DAY entry + standalone GTC stop (floor(qty) whole
# shares). When False: exact current behaviour — floor() everywhere, OTO GTC
# entry+stop submitted atomically. Disable once account exceeds ~$10k and
# whole-share rounding error becomes negligible.
# Applies to MARKET orders only — LIMIT/GTC orders (RSI) always use floor().
FRACTIONAL_ENABLED: bool = True

# ── Engine settings (Phase 8 / 10) ──────────────────────────────────────────
ATR_LENGTH = 14                     # ATR window the engine uses for stops
ENGINE_TIMEFRAME = "1Day"           # Bar timeframe for the live loop
ENGINE_HISTORY_LOOKBACK_DAYS = 300  # Calendar days of stock history per cycle.
                                    # Keep this at >= 300 for 1Day live trading:
                                    # 300 cd ≈ 206 trading days, which safely
                                    # warms up stock/SPY 200-day SMA filters.
                                    # Do not reduce casually — this is a
                                    # central engine invariant, not something
                                    # individual filters should have to enforce.
ENGINE_CYCLE_INTERVAL_SECONDS = 300 # 5 min between cycles for daily strategy
ENGINE_MAX_BAR_AGE_MULTIPLIER = 4.0 # Stale guard: refuse to trade if last bar
                                    # is older than (bar_interval × multiplier)
ENGINE_MARKET_HOURS_ONLY = True     # Only trade during regular session
# Preserve OTO stop-loss legs across bot restarts. Manual liquidation paths
# When True, the engine will read broker.get_open_orders() on stop() and
# explicitly cancel sibling orders before closing a position.
ENGINE_CANCEL_ORDERS_ON_SHUTDOWN = False

# Maximum age in seconds for an unfilled entry LIMIT order before it is
# considered stale and canceled by the engine. Default is 24 hours.
STALE_LIMIT_MAX_AGE_SECONDS: int = int(os.getenv("STALE_LIMIT_MAX_AGE_SECONDS", 86400))
# Consecutive cycles a managed position must be absent from the broker before
# it is declared externally closed (stop-out / manual liquidation). Protects
# against transient API blips that return incomplete position data.
# With WebSocket streaming (Phase 10), this becomes a fallback for gap periods.
ENGINE_EXTERNAL_CLOSE_CONFIRM_CYCLES = 3

if ENGINE_TIMEFRAME == "1Day" and ENGINE_HISTORY_LOOKBACK_DAYS < 300:
    raise ValueError(
        "ENGINE_HISTORY_LOOKBACK_DAYS must be >= 300 when ENGINE_TIMEFRAME='1Day' "
        "to keep 200-day SMA-based filters warmed up safely"
    )

# ── Entry price caps (PLAN 11.32) ────────────────────────────────────────────
# Per-strategy worst-case fill ceiling for MARKET entries. When a policy is
# set, the engine converts the market entry to a marketable DAY LIMIT + OTO
# at min(reference + bps_cap, reference + atr_fraction * ATR). The exchange
# enforces the limit — fills above the cap are impossible.
#
# Why this exists: the 2026-05-11 QCOM Donchian incident filled a MARKET BUY
# at +1205 bps from the signal close. Sizing and ATR stop had been derived
# from the signal close. See PLAN 11.32 and scripts/donchian_chase_distribution.py
# for the calibration analysis (1326 ai_bigtech signals, 12 months).
#
# Donchian-only in v1. SMA and other MARKET strategies stay uncapped until
# paper observation validates the gate.
#
# Cap interpretation: tighter of the two knobs wins. Setting only one is fine.
from execution.entry_guard import EntryPriceCap  # noqa: E402

ENTRY_PRICE_CAPS: dict[str, EntryPriceCap] = {
    "donchian_breakout": EntryPriceCap(
        # 500 bps blocks ~2.3% of historical signals; 2.0 ATR catches the
        # high-vol low-price names (QBTS, IREN) that slip past the bps gate.
        # Both together kill 100% of the top-5 historical outliers including
        # the QCOM-class incident. Tighten on observed paper data.
        max_chase_bps=500,
        max_chase_atr_fraction=2.0,
    ),
}

# ── Reporting settings (Phase 9) ────────────────────────────────────────────
TRADE_LOG_CSV = "logs/trades.csv"           # Legacy CSV trade log (deprecated)
TRADE_LOG_DB_PAPER = "data/trades.db"       # Paper-trading SQLite log
TRADE_LOG_DB_LIVE = "data/trades_live.db"   # Live-trading SQLite log (separate to prevent cross-contamination)
TRADE_LOG_DB = TRADE_LOG_DB_LIVE if LIVE_TRADING else TRADE_LOG_DB_PAPER
DAILY_PNL_DIR = "logs/daily_pnl"            # Daily P&L markdown summaries
WEEKLY_REPORT_DIR = "logs/weekly_reports"    # Weekly summary markdowns
JSON_LOG_FILE = "logs/bot.jsonl"            # Structured JSON log sink
ALERT_LOG_FILE = "logs/alerts.log"          # Dedicated alert log file

# ── Forward-test settings (Phase 10) ───────────────────────────────────────
FORWARD_TEST_DIR = "logs/forward_tests"          # Advisory reconciliation reports

# ── Telegram / messaging (Phase 11.13) ──────────────────────────────────────
# Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in config/.env to enable.
# Leave blank (default) to disable Telegram entirely — bot runs fine without it.
TELEGRAM_BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID: str = os.getenv("TELEGRAM_CHAT_ID", "")
# Set TELEGRAM_COMMANDS_ENABLED=true to enable /status and /halt commands.
# Requires TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID to be set.
TELEGRAM_COMMANDS_ENABLED: bool = (
    os.getenv("TELEGRAM_COMMANDS_ENABLED", "false").lower() in ("true", "1", "yes")
)

# ── Dashboard (Phase 11.14) ──────────────────────────────────────────────────
# Path where the engine writes a JSON state snapshot each cycle.
# The Streamlit dashboard reads this file to show live bot status.
STATE_SNAPSHOT_PATH: str = "data/engine_state.json"
DASHBOARD_PORT: int = int(os.getenv("DASHBOARD_PORT", "8501"))

# ── Market Observatory: delayed-SIP pre-open collection ────────────────────
# Observational only. These records are never read by strategies, risk, or
# execution. The initial cohort is configuration for the reusable collector.
PREOPEN_OBSERVATIONS_ENABLED: bool = os.getenv(
    "PREOPEN_OBSERVATIONS_ENABLED", "true"
).lower() in ("true", "1", "yes")
PREOPEN_OBSERVATION_DB_PATH: str = os.getenv(
    "PREOPEN_OBSERVATION_DB_PATH", "data/market_observations.db"
)
PREOPEN_OBSERVATION_EFFECTIVE_FROM_SESSION: str = os.getenv(
    "PREOPEN_OBSERVATION_EFFECTIVE_FROM_SESSION", "2026-11-04"
)
PREOPEN_OBSERVATION_MAX_KEYS_PER_ROUND: int = int(
    os.getenv("PREOPEN_OBSERVATION_MAX_KEYS_PER_ROUND", "4")
)
PREOPEN_OBSERVATION_INSTRUMENTS: tuple[tuple[str, str, str], ...] = (
    ("SPY", "etf", "broad_market"),
    ("QQQ", "etf", "growth_market"),
    ("XLK", "etf", "technology"),
    ("SOXX", "etf", "semiconductors"),
)

# Earnings research runs only through scripts/earnings_observations.py.
EARNINGS_OBSERVATIONS_ENABLED: bool = os.getenv(
    "EARNINGS_OBSERVATIONS_ENABLED", "false"
).lower() in ("true", "1", "yes")
EARNINGS_OBSERVATION_DB_PATH: str = os.getenv(
    "EARNINGS_OBSERVATION_DB_PATH", "data/earnings_observations.db"
)
EARNINGS_PROTOCOL_VERSION: str = "earnings-cluster-observation-v0.1"
EARNINGS_REGISTRY_PATH: str = os.getenv(
    "EARNINGS_REGISTRY_PATH", "config/earnings_registry_v1.json"
)
EARNINGS_MAX_JOBS: int = 24
EARNINGS_MAX_ROUND_SECONDS: float = 45.0
EARNINGS_MAX_ATTEMPTS: int = 3
EARNINGS_RETRY_SECONDS: int = 300
EARNINGS_SIP_DELAY_MINUTES: int = 16
EARNINGS_OPEN_BUFFER_MINUTES: int = 5
EARNINGS_OPEN_MARK_MINUTES: int = 30
EARNINGS_CALENDAR_PAD_DAYS: int = 21
EARNINGS_DB_TIMEOUT_SECONDS: float = 1.0
EARNINGS_SEC_USER_AGENT: str = os.getenv("EARNINGS_SEC_USER_AGENT", "")
EARNINGS_SEC_MIN_INTERVAL_SECONDS: float = 1.0
EARNINGS_SEC_MAX_BYTES: int = 5_000_000

# EQUITY_PATH_STATE_PATH: the day's account-equity high-water mark and max
#   drawdown, for the daily P&L report's `Max intraday drawdown`. Read at
#   engine startup and re-adopted when the stored UTC day is still today,
#   so `recycle_bot.sh` does not restart the metric at zero and let the
#   second session's shutdown overwrite the day's report with only the
#   post-restart decline. Deliberately NOT folded into
#   STATE_SNAPSHOT_PATH: that file is a display snapshot for the
#   dashboard/operator/alerts, rewritten every cycle and best-effort by
#   contract, and hydrating engine state from it would make report
#   correctness depend on a file nothing promises to keep. Same reasoning
#   (and same atomic tmp→replace write) as OPERATOR_CONTROL_STATE_PATH.
EQUITY_PATH_STATE_PATH: str = "data/equity_path_state.json"

# ── Operator controls (Phase A — PR-2) ──────────────────────────────────────
# Operator command queue + sticky halt. See docs/operator_controls_proposal.md
# §13 Phase A and the operator-controls implementation plan.
#
# OPERATOR_COMMAND_EXPIRY_SECONDS: stale-intent window for controls claimed by
#   the fast heartbeat. Three minutes is comfortably above its five-second
#   cadence while still rejecting commands left behind by a stalled bot.
#
# OPERATOR_ENGINE_THREAD_COMMAND_EXPIRY_SECONDS: wait budget for close, reduce,
#   cancel, and proof-gated latch resolution. These commands stay pending while
#   a strategy cycle is active because their stores are engine-thread-affine.
#   Fifteen minutes covers observed non-stalled cycle durations with margin;
#   commands surviving a severe API stall are rejected as stale.
#
# OPERATOR_COMMAND_HEARTBEAT_SECONDS: target poll cadence for heartbeat-safe
#   controls. Engine-thread commands are checked at safe cycle/sleep boundaries.
#
# OPERATOR_CONTROL_STATE_PATH: durable record of sticky halt state. Read at
#   engine startup so a halt issued before a restart re-engages immediately.
#   Lives outside the SQLite DB so corruption in one file does not lock out
#   the other.
#
# LIFECYCLE_PENDING_GRACE_SECONDS: PR-2 gap 2 fix. The reverse-reconcile
#   pass of `_reconcile_position_lifecycle` skips `pending` lifecycle rows
#   younger than this — gives an in-flight entry submitted just before a
#   bot restart time to either confirm at the broker or transition via
#   `_lifecycle_mark_filled`. Older pending rows are still closed (almost
#   certainly orphaned from a crashed submit). 5 min is longer than the
#   longest fill-confirm window (BROKER_ORDER_CONFIRM_WINDOW_SECONDS).
OPERATOR_COMMAND_EXPIRY_SECONDS: int = 180
OPERATOR_ENGINE_THREAD_COMMAND_EXPIRY_SECONDS: int = 900
OPERATOR_COMMAND_HEARTBEAT_SECONDS: int = 5
OPERATOR_CONTROL_STATE_PATH: str = "data/operator_control_state.json"
LIFECYCLE_PENDING_GRACE_SECONDS: int = 300


# ── Leveraged-ETF trend monitor + paper strategy ─────────────────────────────
#
# The monitor and paper strategy share the benchmark/fund identity but retain
# separate settings: the monitor may show context-only pairs, while the
# tradable map below is an explicit static allowlist with per-pair risk and
# confirmation parameters. Scanner stock-like heuristics remain unchanged;
# leveraged products never enter another strategy through discovery.
#
# LEVERAGED_TREND_PAIRS maps underlying → the leveraged fund it governs, or
#   None when the underlying is watched for context without a named fund.
#   Each entry is an INDEPENDENT state machine: QQQ and XLK track different
#   indices and diverge for months at a time (verified 2026-08-24 — QQQ
#   phased in 2026-04-14, XLK not until 2026-08-10).
#
# LEVERAGED_TREND_EXIT_DAYS / _ENTRY_DAYS are asymmetric on purpose. Exiting
#   on 2 consecutive closes below reacts quickly to a breakdown; re-entering
#   only after 5 consecutive closes above demands more confirmation, which is
#   what suppresses flapping around the line. Both count COMPLETED sessions.
#
# LEVERAGED_TREND_FEED is 'sip', not the engine's 'iex'. The rule keys off the
#   official consolidated close; an IEX daily close is one venue's last trade
#   and can differ by a few cents — enough to flip a marginal day on a
#   threshold rule. Delayed SIP is free on the basic tier and the 15-minute
#   lag is irrelevant to a daily bar read after the close.
#
# LEVERAGED_TREND_SESSION_COMPLETE_ET is when the current session's daily bar
#   is treated as final: the 16:00 ET close plus the 15-minute delayed-SIP
#   lag. Before this time the in-progress bar is dropped so an unfinished
#   close cannot advance a streak.
#
# LEVERAGED_TREND_HISTORY_YEARS covers the SMA warmup (200 sessions ≈ 0.8y)
#   plus enough evaluable history to show several past transitions.
LEVERAGED_TREND_PAIRS: dict[str, str | None] = {
    "QQQ": "TQQQ",
    "XLK": "TECL",
    "SPY": "SPXL",
    # SOXX and SOXL share the NYSE Semiconductor Index benchmark.  SMH
    # tracks a different 25-name MVIS index and is not a clean signal proxy.
    "SOXX": "SOXL",
    "XLF": "FAS",
    "XLE": "ERX",
}
LEVERAGED_TREND_SMA_LENGTH: int = 200
LEVERAGED_TREND_EXIT_DAYS: int = 2
LEVERAGED_TREND_ENTRY_DAYS: int = 5
LEVERAGED_TREND_FEED: str = os.getenv("LEVERAGED_TREND_FEED", "sip").lower()
LEVERAGED_TREND_SESSION_COMPLETE_ET: str = "16:15"
LEVERAGED_TREND_HISTORY_YEARS: int = 5

# Paper activation is deliberately a paper-specific switch. If this remains
# true during any future live-mode transition, forward_test.py refuses startup
# instead of silently activating the strategy with live capital.
LEVERAGED_TREND_PAPER_ENABLED: bool = os.getenv(
    "LEVERAGED_TREND_PAPER_ENABLED", "true"
).lower() in ("true", "1", "yes")

# Per-pair strategy policy. Each target is 5% of account equity, for a maximum
# 20% actual-notional sleeve when all four positions are open. The fund's 3x
# daily target and the currently selected 3x stress-accounting multiplier are
# persisted separately so the latter can be recalibrated without rewriting
# historical positions. No hard stop is configured; exits are signal-only.
LEVERAGED_TREND_INSTRUMENTS: dict[str, dict[str, float | int | str]] = {
    "SPY": {
        "trading_symbol": "SPXL",
        "sma_length": 200,
        "entry_days": 5,
        "exit_days": 2,
        "target_notional_pct": 0.05,
        "stated_leverage_multiplier": 3.0,
        "stress_exposure_multiplier": 3.0,
    },
    "QQQ": {
        "trading_symbol": "TQQQ",
        "sma_length": 200,
        "entry_days": 5,
        "exit_days": 2,
        "target_notional_pct": 0.05,
        "stated_leverage_multiplier": 3.0,
        "stress_exposure_multiplier": 3.0,
    },
    "XLK": {
        "trading_symbol": "TECL",
        "sma_length": 200,
        "entry_days": 5,
        "exit_days": 2,
        "target_notional_pct": 0.05,
        "stated_leverage_multiplier": 3.0,
        "stress_exposure_multiplier": 3.0,
    },
    "SOXX": {
        "trading_symbol": "SOXL",
        "sma_length": 200,
        "entry_days": 5,
        "exit_days": 2,
        "target_notional_pct": 0.05,
        "stated_leverage_multiplier": 3.0,
        "stress_exposure_multiplier": 3.0,
    },
}

# Dashboard metadata is derived from the same execution-instrument registry
# that forward_test.py uses to build slots. Populate it here, after the
# registry exists, so adding/removing a pair cannot leave the Active
# Watchlists panel stale or require a second hardcoded symbol list.
STRATEGY_WATCHLISTS["leveraged_trend"] = [
    str(config["trading_symbol"])
    for config in LEVERAGED_TREND_INSTRUMENTS.values()
]
