"""
Forward-test launcher (Phase 10).

Starts the trading engine on paper with full reporting wired up for a
multi-week forward test. Run with:

    python forward_test.py

The bot runs continuously until SIGINT (Ctrl+C). A market-session scheduler
finalizes daily P&L after the close and catches up missed sessions after sleep
or restart; process shutdown is not treated as end-of-day. After the multi-week
run, use `backtest/reconcile.py` to compare paper fills against backtest
predictions.

Reconcile from code holding the exact configured ``StrategySlot`` used by the
engine. Do not construct a bare strategy: its filters and regime policy are
part of the recorded configuration identity.

    from backtest.reconcile import Reconciler
    r = Reconciler(
        slot.strategy,
        slot.active_symbols(),
        'YYYY-MM-DD',
        'YYYY-MM-DD',
        allowed_regimes=slot.allowed_regimes,
        timeframe=slot.timeframe,
    )
    result = r.run()
    r.write_report(result)
    print(f'matched={result.matched_count} unresolved={result.unresolved_count}')
"""

from __future__ import annotations

import sys
import subprocess
from collections.abc import Callable
from datetime import date, datetime, timezone
from collections import defaultdict

from loguru import logger

from config import settings
from data import fetcher
from data.cache_identity import CacheIdentityMonitor
from engine.trader import EngineConfig, TradingEngine
from execution.broker import AlpacaBroker
from execution.stream import StreamManager
from regime.detector import MarketRegime, RegimeDetector
from risk.allocator import SleeveAllocator
from reporting.alerts import AlertDispatcher, LogFileBackend, TelegramAlertBackend, TelegramCommandListener
from reporting.logger import TradeLogger, install_json_sink
from reporting.daily_scheduler import DailyPnLReportScheduler
from reporting.pnl import PnLTracker
from risk.manager import RiskManager
from data.watchlists import StaticWatchlistSource
from sector.gauge import SectorMomentumGauge
from sector.resolver import SectorResolver
from strategies.base import StrategySlot
from strategies.credit_spread import CreditSpread, CreditSpreadConfig
from strategies.donchian_breakout import DonchianBreakout
from strategies.filters.common import CompositeEdgeFilter
from strategies.filters.credit_spread import CreditSpreadEdgeFilter
from strategies.filters.donchian_breakout import DonchianEdgeFilter
from strategies.filters.rsi_reversion import RSIEdgeFilter
from strategies.filters.sector_momentum import SectorMomentumFilter
from strategies.filters.sma_crossover import SMAEdgeFilter
from strategies.filters.spy_options_reversion import SPYOptionsEdgeFilter
from strategies.rsi_reversion import RSIReversion
from strategies.leveraged_trend import LeveragedTrend
from strategies.sma_crossover import SMACrossover
from strategies.spy_options_reversion import SPYOptionsReversionStrategy
from utils.iv_proxy import IVProxyResolver
from utils.options_lookup import build_opra_quote_lookup


# ── Logging ──────────────────────────────────────────────────────────────────


def _configure_logging() -> None:
    """
    Install this launcher's log sinks. Called from `main()`, NOT at import time.

    These used to run at module scope, which meant merely *importing*
    `forward_test` attached a DEBUG sink to the real `logs/forward_test.log`.
    `tests/test_allowed_regimes_parity.py` imports this module to check the
    regime wiring, and that one import made the entire pytest run write into
    the operator's live log — 437KB per suite run of DRY-RUN orders and fake
    engine cycles interleaved with real bot output. `tests/conftest.py`
    redirects `bot.jsonl`, `alerts.log` and the trade DBs, but it cannot
    intercept a bare `logger.add()` executed at import.

    Bot behaviour is unchanged: `start_bot.sh` runs `python forward_test.py`,
    so `main()` runs and installs exactly the same sinks as before.
    """
    logger.remove()
    logger.add(
        sys.stdout,
        format=(
            "<green>{time:YYYY-MM-DD HH:mm:ss}</green> | "
            "<level>{level: <8}</level> | "
            "<cyan>{name}</cyan>:<cyan>{function}</cyan> | "
            "{message}"
        ),
        level="INFO",
    )
    logger.add("logs/forward_test.log", rotation="10 MB", retention="90 days", level="DEBUG")


def _build_sector_heat_snapshot(
    *,
    gauge: SectorMomentumGauge,
    resolver: SectorResolver,
    slots: list[StrategySlot],
) -> dict:
    """Build a session-stable sector heat payload for the dashboard snapshot."""
    details = {
        sector: gauge.get_details(sector)
        for sector in sorted(settings.SECTOR_ETFS)
    }
    counts = {"hot": 0, "neutral": 0, "cold": 0}
    sectors_payload: dict[str, dict] = {}
    symbol_map: dict[str, list[dict[str, object]]] = defaultdict(list)
    unmapped: list[dict[str, object]] = []

    for sector, detail in details.items():
        counts[detail.classification.value] += 1
        sectors_payload[sector] = {
            "etf_ticker": detail.etf_ticker,
            "score": float(detail.score),
            "classification": detail.classification.value,
            "above_sma200": bool(detail.above_sma200),
            "above_sma50": bool(detail.above_sma50),
            "golden_cross": bool(detail.golden_cross),
            "dist_sma50_pct": float(detail.dist_sma50_pct),
            "vol_confirm": bool(detail.vol_confirm),
            "last_close": float(detail.last_close) if detail.last_close is not None else None,
        }

    for slot in slots:
        strategy_name = slot.strategy.name
        for symbol in slot.active_symbols():
            sector = resolver.resolve(symbol)
            item = {"symbol": symbol, "strategy": strategy_name}
            if sector is None:
                unmapped.append(item)
            else:
                symbol_map[sector].append(item)

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "counts": counts,
        "sectors": sectors_payload,
        "symbol_map": {sector: sorted(items, key=lambda x: (x["symbol"], x["strategy"]))
                       for sector, items in sorted(symbol_map.items())},
        "unmapped": sorted(unmapped, key=lambda x: (x["symbol"], x["strategy"])),
    }


def _build_preopen_observation_scheduler() -> Callable[[], None] | None:
    """Build the observational hook without making bot startup depend on it."""
    if not settings.PREOPEN_OBSERVATIONS_ENABLED:
        return None
    try:
        from data.preopen_observation import InstrumentSpec, UniverseSpec
        from reporting.market_observations import MarketObservationStore
        from reporting.preopen_scheduler import PreopenObservationScheduler

        effective_from = date.fromisoformat(
            settings.PREOPEN_OBSERVATION_EFFECTIVE_FROM_SESSION
        )
        observation_universe = UniverseSpec.build(
            InstrumentSpec(
                symbol=symbol,
                asset_type=asset_type,
                observation_role=role,
                effective_from_session=effective_from,
            )
            for symbol, asset_type, role
            in settings.PREOPEN_OBSERVATION_INSTRUMENTS
        )
        observation_store = MarketObservationStore(
            settings.PREOPEN_OBSERVATION_DB_PATH
        )
        scheduler = PreopenObservationScheduler(
            universe=observation_universe,
            store=observation_store,
            max_keys_per_round=settings.PREOPEN_OBSERVATION_MAX_KEYS_PER_ROUND,
        )
        logger.info(
            "pre-open observations enabled: "
            f"universe={observation_universe.universe_version}, "
            "symbols="
            f"{','.join(item.symbol for item in observation_universe.instruments)}"
        )
        return scheduler
    except Exception as exc:  # noqa: BLE001 - observation-only boundary
        logger.warning(
            "pre-open observation setup failed; collector disabled for this "
            f"process (trading unaffected): {type(exc).__name__}: {exc}"
        )
        return None


def _allowed_regimes(strategy_name: str) -> frozenset:
    """
    Resolve a slot's allowed regimes from `settings.STRATEGY_ALLOWED_REGIMES`.

    These used to be frozenset literals written out here, while
    `STRATEGY_ALLOWED_REGIMES` sat in `config/settings.py` describing the same
    fact. Nothing read the settings dict except `dashboard.py` — so the engine
    ran the literals, the dashboard displayed the dict, and a change to either
    one alone would silently disagree with the other. Editing only the settings
    dict was a no-op on live behaviour.

    Deriving from the dict makes it the single source of truth
    ([[feedback_single_source_of_truth_params]]). `TestAllowedRegimesParity`
    pins the resolution and the resulting sets.
    """
    try:
        names = settings.STRATEGY_ALLOWED_REGIMES[strategy_name]
    except KeyError:
        raise KeyError(
            f"STRATEGY_ALLOWED_REGIMES has no entry for {strategy_name!r}; "
            f"known: {sorted(settings.STRATEGY_ALLOWED_REGIMES)}"
        ) from None
    try:
        return frozenset(MarketRegime[name] for name in names)
    except KeyError as exc:
        raise ValueError(
            f"STRATEGY_ALLOWED_REGIMES[{strategy_name!r}] names an unknown "
            f"regime {exc.args[0]!r}; valid: {[m.name for m in MarketRegime]}"
        ) from None


def _git_version() -> str:
    """Return a concise git identity for the running bot code."""
    try:
        result = subprocess.run(
            ["git", "describe", "--always", "--dirty", "--tags"],
            check=True,
            capture_output=True,
            text=True,
            timeout=2,
        )
        return result.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def main() -> None:
    _configure_logging()
    logger.info("=" * 60)
    logger.info("Forward Test — Paper Trading (Phase 10)")
    logger.info("=" * 60)
    logger.info(f"bot version: {_git_version()}")
    logger.info(f"python={sys.version.split()[0]} paper={settings.ALPACA_PAPER}")
    if settings.LEVERAGED_TREND_PAPER_ENABLED and not settings.ALPACA_PAPER:
        raise RuntimeError(
            "LEVERAGED_TREND_PAPER_ENABLED is paper-only; set it false before "
            "starting any live-mode process"
        )

    # JSON structured log.
    install_json_sink()

    # ── Capital allocator ────────────────────────────────────────────────
    # Enforces per-strategy deployable-capital budgets, with a shared equity
    # pool, isolated options vault, and limited equity-only stretch borrowing.
    # Risk sizing remains in RiskManager; the allocator only supplies strategy
    # capital ceilings and count/concentration guardrails.
    allocator = SleeveAllocator(
        allocations=settings.STRATEGY_ALLOCATIONS,
        total_gross_pct=settings.MAX_GROSS_EXPOSURE_PCT,
        capital_pools=settings.CAPITAL_POOLS,
        stretch_utilization_threshold=settings.ALLOCATOR_STRETCH_UTILIZATION_THRESHOLD,
        default_stretch_pct=settings.ALLOCATOR_DEFAULT_STRETCH_PCT,
        min_trade_notional=settings.MIN_TRADE_NOTIONAL,
        dd_threshold=settings.STRATEGY_SLEEVE_DD_THRESHOLD,
    )

    # ── Regime detector (Phase 10.F2) ───────────────────────────────────
    # Classifies SPY into BEAR / VOLATILE / TRENDING / RANGING once per
    # cycle with a 10-minute TTL cache. Each slot's allowed_regimes gates
    # new entries; exits are never blocked.
    regime = RegimeDetector()

    # ── Sector momentum gauge ──────────────────────────────────────────
    # Maps stock → sector via yfinance metadata (cached in JSON), then
    # scores each sector ETF as HOT / NEUTRAL / COLD.  Strategies choose
    # how to act on the information via sector_entry_policy.
    sector_resolver = SectorResolver(
        valid_sectors=set(settings.SECTOR_ETFS),
        max_age_days=settings.SECTOR_CACHE_MAX_AGE_DAYS,
        max_refreshes_per_hydrate=settings.SECTOR_CACHE_REFRESH_LIMIT,
        total_timeout=settings.SECTOR_CACHE_TOTAL_TIMEOUT_SECONDS,
    )
    all_symbols = list(dict.fromkeys(
        settings.SMA_WATCHLIST + settings.RSI_WATCHLIST + settings.DONCHIAN_WATCHLIST
    ))

    sector_gauge = SectorMomentumGauge(sector_etfs=settings.SECTOR_ETFS)

    # ── Shared IV proxy data layer (PLAN 11.29 + 11.46) ─────────────────
    # One IVProxyResolver instance is shared across every options strategy
    # in the bot — credit-spread filter, SPY-options reversion observation
    # logging, and any future MLEG strategy. Single daily VIX/RVX fetch per
    # source. Before 11.46 each strategy ran its own VIX cache; the shared
    # resolver now serves both the scalar (resolve) and IV-Rank (resolve_rank)
    # paths off one trailing-1y series.
    _iv_resolver = IVProxyResolver()

    # ── Strategy slots ──────────────────────────────────────────────────
    slots = [
        StrategySlot(
            strategy=SMACrossover(
                fast=20, slow=50,
                edge_filter=CompositeEdgeFilter([
                    SMAEdgeFilter(),
                    SectorMomentumFilter(
                        gauge=sector_gauge, resolver=sector_resolver,
                        sector_entry_policy="warn",
                    ),
                ]),
            ),
            watchlist_source=StaticWatchlistSource(
                list(settings.SMA_WATCHLIST), name="sma"
            ),
            # SMA crossover works in both trending and ranging markets;
            # blocked only in BEAR and VOLATILE where edge and risk/reward
            # degrade significantly.
            allowed_regimes=_allowed_regimes("sma_crossover"),
        ),
        StrategySlot(
            strategy=RSIReversion(
                **settings.RSI_REVERSION_PARAMS,
                edge_filter=RSIEdgeFilter(),
            ),
            watchlist_source=StaticWatchlistSource(
                list(settings.RSI_WATCHLIST), name="rsi"
            ),
            # RSI3 quick-exit experiment intentionally trades in all regimes.
            # Protection is stock-local and order/risk based: close > SMA200,
            # liquidity floor, ATR stop, sleeve sizing, max-position caps, and
            # global risk halts. No SPY50, sector, earnings, breakdown, or
            # regime gate is stacked here while live paper evidence is gathered.
            allowed_regimes=None,
        ),
        StrategySlot(
            strategy=DonchianBreakout(
                entry_window=settings.DONCHIAN_ENTRY_WINDOW,
                exit_window=settings.DONCHIAN_EXIT_WINDOW,
                edge_filter=CompositeEdgeFilter([
                    DonchianEdgeFilter(),
                    SectorMomentumFilter(
                        gauge=sector_gauge, resolver=sector_resolver,
                        sector_entry_policy="warn",
                    ),
                ]),
            ),
            watchlist_source=StaticWatchlistSource(
                list(settings.DONCHIAN_WATCHLIST), name="donchian"
            ),
            # Donchian breakout is a pure trend-continuation strategy.
            # TRENDING-only. The per-regime rationale that used to sit here
            # ("RANGING → every N-day high is a false breakout"; "VOLATILE →
            # whipsaws") was MEASURED AND REFUTED on 2026-08-18: on SIP
            # 2016-11→2026-08, ai_bigtech, RANGING entries return mean R 0.71
            # against TRENDING's 0.71, and VOLATILE 0.72 is the best bucket of
            # the four. The gate's measured value is BEAR protection only.
            # Kept at TRENDING pending the `11.59` decision (PR #111 proposes a
            # BEAR-only alternative; it is NOT applied). Canonical rationale:
            # config/settings.py STRATEGY_ALLOWED_REGIMES and
            # docs/donchian_regime_gate_investigation.md — do not restate it
            # here, and do not restore the refuted version.
            # Historical note: the "Sharpe +0.85" figure previously cited here
            # came from a 4y IEX per-symbol sweep ending 2026-04-28 and is NOT
            # comparable to the SIP portfolio-style numbers in the
            # investigation; quote the feed, window and method with either.
            allowed_regimes=_allowed_regimes("donchian_breakout"),
        ),
        StrategySlot(
            strategy=SPYOptionsReversionStrategy(
                rsi_length=14,
                rsi_threshold=45,
                # Share the one IV resolver with the edge filter so the VIX
                # percentile gate and the strategy's BS-sigma / observation
                # logging all read the same daily-cached trailing-1y series.
                edge_filter=SPYOptionsEdgeFilter(iv_resolver=_iv_resolver),
                iv_resolver=_iv_resolver,
            ),
            watchlist_source=StaticWatchlistSource(
                list(settings.STRATEGY_WATCHLISTS["spy_options_reversion"]), name="spy_options"
            ),
            timeframe="5Min",
            # RSI reversion plays oversold bounces — avoid BEAR (stocks keep
            # falling past RSI 30) and VOLATILE (unpredictable snap-backs).
            allowed_regimes=_allowed_regimes("spy_options_reversion"),
        ),
    ]

    # ── Leveraged index trend paper sleeve (PLAN 11.64) ────────────────
    # One slot per pair keeps entry/exit confirmations and sizing independently
    # configurable while sharing one allocator/risk/health strategy identity.
    # Execution bars are the 3x fund; signal_close is joined from the stable
    # unleveraged benchmark. Delayed consolidated SIP is intentional for this
    # completed-daily-close strategy even while other paper slots use IEX.
    if settings.LEVERAGED_TREND_PAPER_ENABLED:
        for _signal_symbol, _pair in settings.LEVERAGED_TREND_INSTRUMENTS.items():
            _trading_symbol = str(_pair["trading_symbol"])
            slots.append(StrategySlot(
                strategy=LeveragedTrend(
                    sma_length=int(_pair["sma_length"]),
                    entry_days=int(_pair["entry_days"]),
                    exit_days=int(_pair["exit_days"]),
                    target_notional_pct=float(_pair["target_notional_pct"]),
                    stated_leverage_multiplier=float(
                        _pair["stated_leverage_multiplier"]
                    ),
                    stress_exposure_multiplier=float(
                        _pair["stress_exposure_multiplier"]
                    ),
                ),
                watchlist_source=StaticWatchlistSource(
                    [_trading_symbol],
                    name=f"leveraged_trend_{_signal_symbol.lower()}",
                ),
                timeframe="1Day",
                allowed_regimes=_allowed_regimes("leveraged_trend"),
                signal_symbols={_trading_symbol: _signal_symbol},
                data_feed=settings.LEVERAGED_TREND_FEED,
            ))

    # ── Credit spread slots (11.29) ──────────────────────────────────────
    # One CreditSpread instance per underlying (SPY + QQQ at v1); all share
    # the `credit_spread` allocator sleeve, the shared ``_iv_resolver``
    # (PLAN 11.46), and one OPRA quote lookup. Daily bars — the trend gate
    # is a 50-day SMA and DTE is measured in days. Never in BEAR/VOLATILE
    # (a vol spike is exactly when short premium hits max loss).
    if settings.CREDIT_SPREAD_PAPER_ENABLED:
        _cs_quote_lookup = build_opra_quote_lookup()
        for _cs_symbol in settings.STRATEGY_WATCHLISTS["credit_spread"]:
            _cs_config = CreditSpreadConfig.from_dict(
                _cs_symbol, settings.CREDIT_SPREAD_INSTRUMENTS[_cs_symbol]
            )
            slots.append(StrategySlot(
                strategy=CreditSpread(
                    _cs_config,
                    edge_filter=CreditSpreadEdgeFilter(
                        iv_proxy_source=_cs_config.iv_proxy_source,
                        min_iv_proxy=_cs_config.min_iv_proxy,
                        trend_sma_buffer_pct=_cs_config.trend_sma_buffer_pct,
                        earnings_blackout_days=_cs_config.earnings_blackout_days,
                        iv_resolver=_iv_resolver,
                    ),
                    iv_resolver=_iv_resolver,
                    quote_lookup=_cs_quote_lookup,
                ),
                watchlist_source=StaticWatchlistSource(
                    [_cs_symbol], name=f"credit_spread_{_cs_symbol.lower()}"
                ),
                allowed_regimes=_allowed_regimes("credit_spread"),
            ))

    # Risk manager with production settings (shared across all slots).
    risk = RiskManager()

    # WebSocket stream for real-time fill/stop-out detection (Phase 10.E1).
    stream = StreamManager(
        api_key=settings.ALPACA_API_KEY or "",
        secret_key=settings.ALPACA_SECRET_KEY or "",
        paper=settings.ALPACA_PAPER,
    )

    # Broker (paper) — stream wired for stream-first fill detection.
    broker = AlpacaBroker(stream_manager=stream)

    # Reporting.
    trade_logger = TradeLogger()
    pnl_tracker = PnLTracker()

    # Pluggable alert backends — Telegram is opt-in via env vars.
    alert_backends = [LogFileBackend()]
    telegram_backend: TelegramAlertBackend | None = None
    if settings.TELEGRAM_BOT_TOKEN and settings.TELEGRAM_CHAT_ID:
        telegram_backend = TelegramAlertBackend(
            settings.TELEGRAM_BOT_TOKEN, settings.TELEGRAM_CHAT_ID
        )
        alert_backends.append(telegram_backend)
        logger.info("Telegram alert backend enabled")
    alerts = AlertDispatcher(backends=alert_backends)

    # Engine config (engine-level only; symbols/timeframes live on slots).
    config = EngineConfig(
        history_lookback_days=settings.ENGINE_HISTORY_LOOKBACK_DAYS,
        cycle_interval_seconds=settings.ENGINE_CYCLE_INTERVAL_SECONDS,
        max_bar_age_multiplier=settings.ENGINE_MAX_BAR_AGE_MULTIPLIER,
        market_hours_only=True,
        cancel_orders_on_shutdown=settings.ENGINE_CANCEL_ORDERS_ON_SHUTDOWN,
    )

    engine = TradingEngine(
        slots=slots,
        risk=risk,
        broker=broker,
        config=config,
        trade_logger=trade_logger,
        pnl_tracker=pnl_tracker,
        alerts=alerts,
        stream_manager=stream,
        regime_detector=regime,
        allocator=allocator,
        sector_resolver=sector_resolver,
    )

    def _refresh_sector_context() -> None:
        """Refresh sector metadata/heat only after broker safety is restored."""
        sector_resolver.hydrate(all_symbols)
        engine._sector_heat = _build_sector_heat_snapshot(
            gauge=sector_gauge,
            resolver=sector_resolver,
            slots=slots,
        )

    slot_desc = ", ".join(
        f"{s.strategy.name}({s.active_symbols()})" for s in slots
    )
    logger.info(f"slots: {slot_desc}")
    logger.info(f"cycle={config.cycle_interval_seconds}s")
    logger.info("starting engine — Ctrl+C to stop")
    logger.info("after multi-week run, use backtest/reconcile.py to evaluate")

    # Start Telegram command listener if configured (runs as daemon thread).
    if (
        telegram_backend is not None
        and settings.TELEGRAM_COMMANDS_ENABLED
    ):
        cmd_listener = TelegramCommandListener(telegram_backend)
        cmd_listener.start(engine)
        logger.info("Telegram command listener started (/status, /halt)")

    # PLAN 11.10g: Strategy Health & Edge review scheduler. Wired
    # as engine's post_cycle_hook so the Monday-completed-week weekly,
    # first-of-month monthly, and first-of-month trailing-365-day
    # reviewers run alongside the trading loop without needing an
    # external cron / systemd timer.
    #
    # The long window exists because the weekly and monthly assessments
    # filter trades by date, so their sample never accumulates toward
    # STRATEGY_MIN_TRADES_FOR_VERDICT and both report INSUFFICIENT
    # indefinitely at this bot's trade rate. It runs observationally
    # (persist_state=False AND use_persistence=False) so a non-weekly
    # observation can neither advance nor satisfy the 3-consecutive-
    # weekly-checks silent-killer gate. See docs/strategy_health_design.md
    # section 10.
    # Hook failure is absorbed by the engine's try/except wrap —
    # never crashes the trading loop.
    from strategies.health.scheduler import HealthReviewScheduler
    health_scheduler = HealthReviewScheduler(
        conn_factory=lambda: trade_logger._ensure_db(),
        dispatcher=alerts,
        # The same Monday trigger writes the weekly P&L digest. Before
        # this, `generate_weekly_report` was reachable only from tests
        # and phase9_verify, so no weekly report was ever produced in
        # live operation.
        pnl_tracker=pnl_tracker,
    )

    # A process shutdown is not end-of-day. Finalize only completed Alpaca
    # sessions, and catch up after laptop sleep/restarts one session per cycle.
    daily_pnl_scheduler = DailyPnLReportScheduler(
        tracker=pnl_tracker,
        broker=broker,
        engine=engine,
        dispatcher=alerts,
    )

    def _historical_symbols() -> set[str]:
        """Include both execution symbols and the assets supplying their signals."""
        symbols = set()
        for slot in slots:
            active = slot.active_symbols()
            symbols.update(active)
            symbols.update(slot.signal_symbol_for(symbol) for symbol in active)
        return symbols

    identity_monitor = CacheIdentityMonitor(
        fetcher.CACHE_DIR, broker.active_equity_asset_ids, _historical_symbols,
    )
    post_cycle_hooks = [daily_pnl_scheduler, health_scheduler]
    preopen_scheduler = _build_preopen_observation_scheduler()
    if preopen_scheduler is not None:
        post_cycle_hooks.append(preopen_scheduler)

    from utils.hooks import CompositePostCycleHook
    post_cycle_hook = CompositePostCycleHook(*post_cycle_hooks)

    try:
        engine.start(
            post_safety_startup_hook=CompositePostCycleHook(
                identity_monitor, _refresh_sector_context,
            ),
            pre_cycle_hook=identity_monitor,
            post_cycle_hook=post_cycle_hook,
        )
    finally:
        # One final scheduler pass is harmless and idempotent. Before market
        # close it does nothing; after close it can finalize the session even
        # when shutdown lands between normal engine cycles.
        daily_pnl_scheduler()
        logger.info("forward test session ended")


if __name__ == "__main__":
    main()
