"""
Per-strategy benchmark returns for EdgeReport vs-benchmark comparison.

Design §5.3 (Grinold-Kahn canonical benchmarking): benchmark against the
universe the strategy is *expressing a view on*, not against SPY. A
trend-following strategy that returns +18% while its watchlist's BH
returned +25% is destroying value despite positive raw P&L.

Per-strategy benchmark mapping:
  - SMA crossover         → equal-weight BH of SMA_WATCHLIST
  - RSI reversion         → equal-weight BH of RSI_WATCHLIST
  - Donchian breakout     → equal-weight BH of the configured watchlist
  - SPY options reversion → delta-equivalent SPY shares (callers compute
                            from the strategy's delta exposure history;
                            this module provides the SPY BH primitive)
  - Credit spreads        → underlying-BH (SPY/QQQ) — v1 placeholder; the
                            short-vol replicator (SVXY) is follow-up §F11

Benchmark bars are fetched through the historical cache. A basket
measurement carries both its optional return and constituent coverage.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from typing import Iterable

import pandas as pd
from loguru import logger

from data.fetcher import fetch_symbol


@dataclass(frozen=True)
class BenchmarkResult:
    """A benchmark measurement and its constituent coverage."""

    value: float | None
    usable_symbols: int
    expected_symbols: int


def buy_and_hold_return(df: pd.DataFrame | None) -> float | None:
    """Total return of buy-on-first-bar / hold-to-last-bar.

    Uses first bar's open and last bar's close — mirrors the convention
    in `scripts/backtest_bollinger_squeeze.py:buy_and_hold_return` so
    backtest reports and health reports use the same definition.

    Returns None when there are too few bars or either endpoint is invalid.
    """
    if df is None or len(df) < 2:
        return None
    try:
        first_open = float(df["open"].iloc[0])
        last_close = float(df["close"].iloc[-1])
    except (KeyError, TypeError, ValueError):
        return None
    if not (
        isfinite(first_open) and first_open > 0
        and isfinite(last_close) and last_close > 0
    ):
        return None
    value = last_close / first_open - 1.0
    return value if isfinite(value) else None


def equal_weight_bh_return(
    symbols: Iterable[str],
    start: datetime,
    end: datetime,
    *,
    timeframe: str = "1Day",
) -> BenchmarkResult:
    """Equal-weight average of buy-and-hold returns over `[start, end]`.

    Measure the configured basket only when every constituent has usable
    bars. Return coverage even when the comparison is unavailable.

    Cost: O(N_symbols) calls to `fetch_symbol`, which is cache-backed —
    typical weekly/monthly recompute is sub-second after warm-up.
    """
    sym_list = [s for s in symbols if s]
    # Strategy-health benchmark is research/analytics — it compares to
    # envelopes built by scripts/build_envelopes.py which uses
    # BACKTEST_DATA_FEED. Use the same feed here so the comparison is
    # apples-to-apples. The post-cycle-hook timing is incidental; the
    # benchmark is not an execution-replay tool.
    from config.settings import BACKTEST_DATA_FEED
    returns: list[float] = []
    for sym in sym_list:
        try:
            df, _ = fetch_symbol(sym, start, end, timeframe, feed=BACKTEST_DATA_FEED)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f"benchmark fetch failed for {sym} [{start.date()}..{end.date()}]: {exc}"
            )
            continue
        ret = buy_and_hold_return(df)
        if ret is None:
            logger.warning(f"benchmark: insufficient or invalid bars for {sym}")
            continue
        returns.append(ret)
    usable, expected = len(returns), len(sym_list)
    value = None
    if usable and usable == expected:
        value = sum(ret / usable for ret in returns)
    return BenchmarkResult(value, usable, expected)


# ── Per-strategy benchmark resolvers (design §5.3 table) ──────────────
# The build script + EdgeAssessor look up which symbols to fetch for
# each strategy by calling these. Kept as functions (not a dict) so the
# resolution can do conditional things later (e.g. credit spread
# multi-instrument benchmarks summing SPY+QQQ allocations) without
# breaking call sites.


def benchmark_symbols_for(strategy: str) -> list[str]:
    """Return the symbols whose equal-weight BH defines the benchmark
    for `strategy`.

    Lazy import of `config.settings` so this module is importable in
    contexts where settings hasn't been initialized (e.g. envelope-build
    smoke tests).

    For options strategies: returns the underlying ticker(s) — the
    EdgeAssessor handles the delta-equivalent / underlying-BH framing
    based on the strategy's position composition.
    """
    from config import settings

    # SMA / RSI / Donchian → their own watchlists (verbatim from settings).
    watchlists = getattr(settings, "STRATEGY_WATCHLISTS", {})
    if strategy in watchlists:
        return list(watchlists[strategy])

    # Options strategies → underlying tickers (v1 placeholder).
    # Credit spread benchmark short-vol replicator is follow-up §F11.
    if strategy == "spy_options_reversion":
        return ["SPY"]
    if strategy == "credit_spread":
        # Per design §5.3 table: underlying-BH (SPY/QQQ) for v1.
        # Reads the CREDIT_SPREAD_INSTRUMENTS config to discover what's
        # actually configured; falls back to SPY+QQQ if absent.
        instruments = getattr(settings, "CREDIT_SPREAD_INSTRUMENTS", None)
        if instruments:
            return list(instruments.keys())
        return ["SPY", "QQQ"]

    logger.warning(
        f"benchmark_symbols_for({strategy!r}): no benchmark mapping defined; "
        f"returning empty list (EdgeAssessor will report 'no benchmark available')."
    )
    return []
