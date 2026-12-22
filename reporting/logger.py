"""
Trade logging and structured JSON sink (Phase 9 → migrated to SQLite in Step 5).

Two responsibilities:

1. **Structured JSON log sink** — adds a loguru sink that writes JSONL
   alongside the human-readable console output. Every log line becomes a
   machine-parseable record for downstream monitoring.

2. **TradeLogger** — inserts a row to the SQLite trades table after every
   fill. The database is the append-only audit trail of every order the bot
   placed, with slippage data baked in.

Design principles:
  - The schema is fixed at table-creation time; reads happen in
    `reporting/pnl.py`, `backtest/reconcile.py`, and in operator tools —
    never in the hot path.
  - All writes are append-only (INSERT). We never UPDATE or DELETE rows.
  - `_ensure_db` is called lazily on first write, not at import time, so
    tests that never write don't need the filesystem.
"""

from __future__ import annotations

import math
import os
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal


SlippageBenchmarkKind = Literal[
    "arrival_midpoint",
    "decision_price",
    "fallback_latest_close",
    "active_stop_price",
    "combo_limit",
    "limit_price",
    "unavailable",
]

SlippageMeasurementQuality = Literal[
    "primary",
    "fallback",
    "recovered",
    "unavailable",
]


# ── Slippage metric families ─────────────────────────────────────────────────
#
# `slippage_adverse_bps` is one physical column holding three conceptually
# incommensurable measurements, told apart only by `slippage_benchmark_kind`.
# `docs/slippage_unification_design.md` names the families and states, for the
# drift kill switch: "Do not use ... implementation shortfall, stop-gap
# erosion."
#
# That constraint was unenforceable while consumers filtered on
# `slippage_measurement_quality` alone: quality answers "how much do we trust
# this measurement", not "what does it measure". `fallback` quality pairs 1:1
# with the `fallback_latest_close` benchmark, which is implementation
# shortfall — so the whitelist admitted exactly the rows the design forbids.
#
# Classifying here, next to the enum that defines the vocabulary, makes the
# family a property of the data instead of something each consumer has to
# remember. `TestSlippageFamilies::test_every_benchmark_kind_is_classified`
# fails if a new kind is added to the Literal without being placed in a family.

EXECUTION_QUALITY_KINDS: frozenset[str] = frozenset({
    "arrival_midpoint",   # market fill vs NBBO midpoint captured at submit
    "combo_limit",        # spread fill vs the combo limit we submitted
})

# Arrival-midpoint contract v2 adds both freshness and <=10 bps spread
# certification. Pre-existing rows have no version and are excluded from
# drift-monitor startup seeding even if their old writer called them primary.
ARRIVAL_MIDPOINT_CONTRACT_VERSION = 2

IMPLEMENTATION_SHORTFALL_KINDS: frozenset[str] = frozenset({
    "decision_price",         # fill vs the price the strategy decided on
    "fallback_latest_close",  # fill vs a prior bar close — market drift
})

STOP_GAP_KINDS: frozenset[str] = frozenset({
    "active_stop_price",  # fill vs the stop level that released the order
})

# Kinds that carry no honest measurement at all. LIMIT fills live here: a
# resting limit filled at its own limit price yields a structural zero, not
# an execution-quality reading (design doc §2).
UNMEASURED_KINDS: frozenset[str] = frozenset({
    "limit_price",
    "unavailable",
})

# Quality tiers whose benchmark was observed live rather than reconstructed
# after the fact. Retained from the Phase 2 migration: `recovered` benchmarks
# are rebuilt from broker history and `unavailable` has none, so neither
# belongs in a distribution used to judge live execution.
CALIBRATION_GRADE_QUALITIES: frozenset[str] = frozenset({"primary", "fallback"})


def is_execution_quality_measurement(
    benchmark_kind: str | None,
    measurement_quality: str | None,
    measurement_version: int | None = None,
) -> bool:
    """True when a row's slippage value actually measures execution quality.

    The benchmark has to belong to the execution-quality family (what is
    being measured), the quality tier has to be live rather than reconstructed
    (how much we trust it), and arrival-midpoint rows must use the current
    measurement contract.

    Arrival-midpoint rows additionally require the current measurement
    contract version. Older rows predate quote freshness/spread certification
    and cannot be made trustworthy after the fact. Other benchmark families
    are unaffected by that writer-specific migration.

    This is the single definition consumed by the drift kill switch, health,
    calibration, PnL, dashboard and reconcile. Callers must not re-implement it.
    """
    family_and_quality_match = (
        benchmark_kind in EXECUTION_QUALITY_KINDS
        and measurement_quality in CALIBRATION_GRADE_QUALITIES
    )
    if not family_and_quality_match:
        return False
    return (
        benchmark_kind != "arrival_midpoint"
        or (
            measurement_version is not None
            and measurement_version >= ARRIVAL_MIDPOINT_CONTRACT_VERSION
        )
    )


def execution_quality_sql() -> tuple[str, tuple[str, ...]]:
    """SQL fragment + bind params selecting execution-quality rows.

    Returns a ``WHERE``-clause fragment (no leading ``AND``) and the
    parameters to bind, so SQL consumers share one definition with the
    in-Python `is_execution_quality_measurement` predicate. Values are
    sorted so the generated SQL is stable across runs.
    """
    kinds = tuple(sorted(EXECUTION_QUALITY_KINDS))
    qualities = tuple(sorted(CALIBRATION_GRADE_QUALITIES))
    fragment = (
        f"slippage_benchmark_kind IN ({', '.join('?' * len(kinds))}) "
        f"AND slippage_measurement_quality IN ({', '.join('?' * len(qualities))}) "
        "AND (slippage_benchmark_kind != 'arrival_midpoint' "
        "OR slippage_measurement_version >= ?)"
    )
    return fragment, kinds + qualities + (ARRIVAL_MIDPOINT_CONTRACT_VERSION,)


from loguru import logger

from config import settings
from utils.option_symbols import owner_key_for

_OCC_OPTION_SYMBOL = re.compile(r"^[A-Z]{1,6}[0-9]{6}[CP][0-9]{8}$")


def risk_basis_qty(filled_qty: "float | int | None") -> float:
    """Quantity actually **held** — the cumulative filled amount.

    `initial_risk_dollars` records risk that was really carried, so its
    quantity basis is what filled, never what was requested. The intended
    size already has its own column, `risk_budget_dollars`; conflating the
    two makes "deployed risk vs budget" (PLAN 11.48) compare a number
    against itself.

    **Why not `requested_qty`.** The first version of this fix preferred
    requested whenever the fill was in flight, to stop the SMCI 2026-08-14
    freeze (logged at a 54-share partial, `qty` went on to 73). That traded
    under-recording for over-recording: if 54 of 73 fill and the remainder
    is cancelled, only 54 were ever held, but the row would permanently
    claim risk for 73 — overstating risk by 35% and understating every
    R-multiple on that trade by the same amount. Reviewed and rejected on
    PR #105.

    The freeze is fixed instead by letting the value **follow the fills**:
    `initial_risk_dollars` is LATEST-NON-NULL in the upsert, so each
    successive fill event rewrites it, and the last write — whether that is
    the completing fill or a cancellation — is the one that stands. Correct
    at every point, without predicting the outcome.

    Returns 0.0 when nothing has filled; callers record NULL rather than a
    zero, since a zero risk is indistinguishable from a missing measurement
    once stored (the failure mode PLAN 11.58(b) tracks).
    """
    return float(filled_qty or 0.0)


def _contract_multiplier(symbol: str) -> int:
    """Return the contract multiplier for equities vs OCC option symbols."""
    return 100 if _OCC_OPTION_SYMBOL.match(symbol or "") else 1


def single_leg_realized_slippage_bps(
    *,
    side: str,
    reference_price: float | None,
    actual_fill_price: float | None,
) -> float:
    """
    Signed single-leg slippage against the intended reference price.

    Positive is adverse execution; negative is price improvement. For buys,
    paying more than the reference is adverse. For sells, receiving less than
    the reference is adverse.
    """
    if reference_price is None or actual_fill_price is None:
        return 0.0
    reference = float(reference_price)
    actual = float(actual_fill_price)
    if reference <= 0:
        return 0.0
    normalized_side = side.lower()
    if normalized_side == "buy":
        bps = (actual - reference) / reference * 10_000
    elif normalized_side == "sell":
        bps = (reference - actual) / reference * 10_000
    else:
        bps = abs(actual - reference) / reference * 10_000
    return round(bps, 2)


def mleg_realized_slippage_bps(
    *,
    opening: bool,
    submitted_limit_price: float | None,
    actual_net_price: float | None,
) -> float:
    """
    Realized combo slippage vs the submitted MLEG limit.

    Positive is adverse execution; negative is price improvement. Opening
    credit orders prefer a larger credit, while closing debit orders prefer a
    smaller debit. Prices may arrive signed from Alpaca, so compare absolute
    net prices.
    """
    if submitted_limit_price is None or actual_net_price is None:
        return 0.0
    benchmark = abs(float(submitted_limit_price))
    actual = abs(float(actual_net_price))
    if benchmark <= 0:
        return 0.0
    if opening:
        bps = (benchmark - actual) / benchmark * 10_000
    else:
        bps = (actual - benchmark) / benchmark * 10_000
    return round(bps, 2)


# ── Single-leg open-state replay ────────────────────────────────────────────

# Provenance of the weighted entry-fill basis reconstructed by
# `replay_single_leg_rows`. Realized P&L may only be booked against a
# BROKER_FILL basis (PLAN "Durable Design Decisions": broker fill cost
# basis, never the strategy's decision/reference price). A
# REFERENCE_FALLBACK or MIXED basis is still useful for ownership /
# quantity reconstruction, but writers must not silently turn it into
# realized P&L.
ENTRY_BASIS_BROKER_FILL = "broker_fill"
ENTRY_BASIS_REFERENCE_FALLBACK = "reference_fallback"
ENTRY_BASIS_MIXED = "mixed"

# Trade-log rows store fractional quantities as floats. Treat values at or
# below this threshold as flat everywhere in replay so a fully closed prior
# position cannot contaminate a later re-entry through binary roundoff.
_REPLAY_QTY_EPSILON = 1e-9


def _replay_event_time(row: Any) -> datetime:
    """Best-effort UTC event time for a trades row, for replay ordering.

    Unparseable or missing timestamps sort first (they predate the
    ISO-normalized writers), with the row id as the tiebreaker.
    """
    raw = row["timestamp"]
    if raw:
        try:
            parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        except ValueError:
            logger.warning(
                f"trade log replay: unparseable timestamp {raw!r} on row "
                f"id={row['id']} — sorting it before all timestamped rows"
            )
    return datetime.min.replace(tzinfo=timezone.utc)


def replay_single_leg_rows(rows: Any) -> dict[str, dict[str, Any]]:
    """Replay single-leg trade rows into per-symbol open state.

    ``rows`` are sqlite3.Row-like mappings with at least: id, timestamp,
    symbol, strategy, side, qty, filled_qty, stop_price, avg_fill_price,
    entry_reference_price, initial_stop_loss, initial_risk_per_share,
    entry_timestamp. They may arrive in any order — the replay sorts by
    (event timestamp, id). Insertion order (id) is NOT chronological:
    reconciliation backfills exit rows with higher ids and earlier
    execution timestamps, and an id-ordered replay would blend adjacent
    positions of the same symbol into one weighted basis.

    Each symbol's state carries ``entry_fill_price_source`` — one of
    the ENTRY_BASIS_* constants, or None while flat — recording whether
    the weighted basis traces purely to broker fills or (partly) to the
    legacy entry_reference_price fallback for buy rows that lack
    ``avg_fill_price``.

    This state has a live-money consumer beyond P&L bookkeeping:
    ``read_latest_open_stop_price`` feeds the engine's
    ``_repair_missing_protective_stops``, so ``stop_price`` here
    decides where a replacement broker stop is placed. Under the old
    id-ordered replay, a trade-320-shaped history (buy → backfilled
    partial sell → buy) left ``stop_price`` stale from the PREVIOUS
    position — in production the June 2026 QCOM stop was repaired at
    the May position's 195.57 level instead of the intended 218.64,
    riding ~$370 of avoidable loss to 195.51 after price traded
    through 218.64 with no exit.
    """
    ordered = sorted(
        rows, key=lambda row: (_replay_event_time(row), int(row["id"]))
    )
    state: dict[str, dict[str, Any]] = {}
    for row in ordered:
        symbol = row["symbol"]
        side = str(row["side"] or "").lower()
        qty_raw = row["filled_qty"] if row["filled_qty"] is not None else row["qty"]
        qty = float(qty_raw or 0.0)
        current = state.get(symbol)
        if current is None:
            current = {
                "strategy": None,
                "open_qty": 0.0,
                "stop_price": None,
                "entry_reference_price": None,
                "entry_fill_price": None,
                "entry_fill_price_source": None,
                "initial_stop_loss": None,
                "initial_risk_per_share": None,
                "entry_timestamp": None,
            }
            state[symbol] = current

        if side == "buy":
            if current["open_qty"] <= _REPLAY_QTY_EPSILON:
                current["open_qty"] = 0.0
                current["strategy"] = row["strategy"]
                current["stop_price"] = (
                    float(row["stop_price"]) if row["stop_price"] is not None else None
                )
                current["entry_reference_price"] = (
                    float(row["entry_reference_price"])
                    if row["entry_reference_price"] is not None else None
                )
                current["initial_stop_loss"] = (
                    float(row["initial_stop_loss"])
                    if row["initial_stop_loss"] is not None else None
                )
                current["initial_risk_per_share"] = (
                    float(row["initial_risk_per_share"])
                    if row["initial_risk_per_share"] is not None else None
                )
                current["entry_timestamp"] = row["entry_timestamp"]
            # Legacy rows may lack a broker fill; the reference-price
            # fallback keeps qty/ownership reconstruction working for
            # them, but the resulting basis is tagged so no writer can
            # silently book realized P&L against a reference price.
            chunk_source = (
                ENTRY_BASIS_BROKER_FILL
                if row["avg_fill_price"] is not None
                else ENTRY_BASIS_REFERENCE_FALLBACK
            )
            fill_price_raw = (
                row["avg_fill_price"]
                if row["avg_fill_price"] is not None
                else row["entry_reference_price"]
            )
            fill_price = (
                float(fill_price_raw) if fill_price_raw is not None else None
            )
            if fill_price is not None and fill_price > 0 and qty > 0:
                existing_qty = max(0.0, float(current["open_qty"]))
                existing_price = current["entry_fill_price"]
                if existing_qty <= 0 or existing_price is None:
                    current["entry_fill_price"] = fill_price
                    current["entry_fill_price_source"] = chunk_source
                else:
                    current["entry_fill_price"] = (
                        float(existing_price) * existing_qty + fill_price * qty
                    ) / (existing_qty + qty)
                    if current["entry_fill_price_source"] != chunk_source:
                        current["entry_fill_price_source"] = ENTRY_BASIS_MIXED
            current["open_qty"] += qty
            continue

        if side == "sell":
            if qty <= 0:
                current["open_qty"] = 0.0
            else:
                current["open_qty"] = max(0.0, current["open_qty"] - qty)
            if current["open_qty"] <= _REPLAY_QTY_EPSILON:
                current["open_qty"] = 0.0
                current["strategy"] = None
                current["stop_price"] = None
                current["entry_reference_price"] = None
                current["entry_fill_price"] = None
                current["entry_fill_price_source"] = None
                current["initial_stop_loss"] = None
                current["initial_risk_per_share"] = None
                current["entry_timestamp"] = None
    return state


# ── Structured JSON sink ────────────────────────────────────────────────────


def install_json_sink(path: str | None = None) -> int:
    """
    Add a JSONL loguru sink. Returns the sink ID so callers can remove it
    in tests if needed.
    """
    path = path or settings.JSON_LOG_FILE
    os.makedirs(os.path.dirname(path), exist_ok=True)
    sink_id = logger.add(
        path,
        serialize=True,
        rotation="10 MB",
        retention="30 days",
        level="DEBUG",
    )
    return sink_id


# ── Schema ──────────────────────────────────────────────────────────────────

TRADE_COLUMNS = [
    "timestamp",
    "symbol",
    "side",
    "qty",
    "avg_fill_price",
    "order_id",
    "strategy",
    "reason",
    "stop_price",
    "entry_reference_price",
    "modeled_slippage_bps",
    "realized_slippage_bps",
    "order_type",
    "status",
    "requested_qty",
    "filled_qty",
    "risk_budget_dollars",
    "approved_risk_dollars",
    "risk_clip_kind",
    "applied_size_multiplier",
    "initial_stop_loss",
    "initial_risk_per_share",
    "initial_risk_dollars",
    "realized_pnl",
    "r_multiple",
    "entry_timestamp",
    "exit_timestamp",
    "position_id",
    "position_type",
    "position_uid",
    "slippage_benchmark_price",
    "slippage_benchmark_kind",
    "slippage_benchmark_timestamp",
    "slippage_measurement_quality",
    "slippage_measurement_version",
    "slippage_signed_bps",
    "slippage_adverse_bps",
    "stop_trigger_price",
]

# Keep the old name as an alias for backwards compatibility with tests
# that import TRADE_CSV_COLUMNS.
TRADE_CSV_COLUMNS = TRADE_COLUMNS

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS trades (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp             TEXT    NOT NULL,
    symbol                TEXT    NOT NULL,
    side                  TEXT    NOT NULL,
    qty                   REAL    NOT NULL,
    avg_fill_price        REAL,
    order_id              TEXT,
    strategy              TEXT    NOT NULL,
    reason                TEXT    NOT NULL,
    stop_price            REAL,
    entry_reference_price REAL,
    modeled_slippage_bps  REAL,
    realized_slippage_bps REAL,
    order_type            TEXT,
    status                TEXT    NOT NULL,
    requested_qty         REAL,
    filled_qty            REAL,
    risk_budget_dollars   REAL,
    approved_risk_dollars REAL,
    risk_clip_kind        TEXT,
    applied_size_multiplier REAL,
    initial_stop_loss     REAL,
    initial_risk_per_share REAL,
    initial_risk_dollars  REAL,
    realized_pnl          REAL,
    r_multiple            REAL,
    entry_timestamp       TEXT,
    exit_timestamp        TEXT,
    position_id           TEXT,
    position_type         TEXT,
    position_uid          TEXT,
    slippage_benchmark_price     REAL,
    slippage_benchmark_kind      TEXT,
    slippage_benchmark_timestamp TEXT,
    slippage_measurement_quality TEXT,
    slippage_measurement_version INTEGER,
    slippage_signed_bps          REAL,
    slippage_adverse_bps         REAL,
    stop_trigger_price           REAL
);
"""

_MIGRATION_COLUMNS = {
    # PLAN 11.58(b): defensively restore the reference column on incomplete
    # legacy schemas before normalizing its old zero sentinel. The shipped
    # SQLite schema has always included avg_fill_price, so that core column
    # does not belong in this additive-migration list.
    "entry_reference_price": "REAL",
    # PLAN 11.54 — dollars the strategy INTENDED to risk on this trade
    # (`equity x risk_per_trade_pct` at sizing time). Nullable; rows
    # predating 2026-08-03 are NULL and must stay that way. Do NOT
    # backfill from current config: the pct for donchian_breakout changed
    # on 2026-07-14 (11.48), so a backfill would fabricate a denominator
    # that was never used and make "deployed risk vs budget" look
    # answerable for entries where it is not.
    "risk_budget_dollars": "REAL",
    "approved_risk_dollars": "REAL",
    "risk_clip_kind": "TEXT",
    "applied_size_multiplier": "REAL",
    "initial_stop_loss": "REAL",
    "initial_risk_per_share": "REAL",
    "initial_risk_dollars": "REAL",
    "realized_pnl": "REAL",
    "r_multiple": "REAL",
    "entry_timestamp": "TEXT",
    "exit_timestamp": "TEXT",
    "position_id": "TEXT",
    "position_type": "TEXT",
    # Operator Controls Phase A — immutable per-lifecycle ID. Added as a
    # nullable column; pre-existing rows are NULL (no consumer in
    # Phase A relies on backfilling them). New trades passed
    # `position_uid=...` populate it. The other three columns from
    # proposal §8 (parent_position_uid, operator_command_uid,
    # client_order_id) are deferred to Phase C bundle per the
    # implementation plan — they will be added when their first
    # consumer ships.
    "position_uid": "TEXT",
    # Order lifecycle foundation (PR #59 §6.5) — audit-only metadata
    # capturing Alpaca's per-fill execution_id from stream trade_update
    # events. No UNIQUE constraint per the discovery doc; dedup on
    # trades is by order_id (with the partial UNIQUE index below).
    "execution_id": "TEXT",
    # Slippage unification — see docs/slippage_unification_design.md and
    # docs/slippage_unification_tracker.md. All nullable; pre-existing
    # rows remain NULL. Writers populate these per the per-codepath
    # contract over Phase 1; legacy columns continue to dual-write.
    "slippage_benchmark_price": "REAL",
    "slippage_benchmark_kind": "TEXT",
    "slippage_benchmark_timestamp": "TEXT",
    "slippage_measurement_quality": "TEXT",
    "slippage_measurement_version": "INTEGER",
    "slippage_signed_bps": "REAL",
    "slippage_adverse_bps": "REAL",
    "stop_trigger_price": "REAL",
}

# Index on position_id for fast spread leg grouping. Idempotent.
_POSITION_ID_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_trades_position_id "
    "ON trades(position_id)"
)

# Operator Controls Phase A — index on position_uid for fast
# show-position lookups in the operator CLI.
_POSITION_UID_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_trades_position_uid "
    "ON trades(position_uid)"
)

# Backfill: existing rows pre-PR-11.27 are all single-leg, with
# position_id = symbol. Run once per database after the ALTERs.
# One-shot backfill for rows that pre-date PR 11.27. Rows with a lifecycle UID
# use it as logical identity; older rows without one retain the exact broker
# symbol. No option contract is collapsed to its underlying.
# Guarded by `WHERE position_id IS NULL` so explicit writes (future spreads)
# are never overwritten on subsequent startups.
#
# PR #60 round 3 fix (P2): BACKFILL must populate position_id on rows
# that are explicit single_leg but missing position_id too. Round 2's
# predicate skipped them — leaving a partially-migrated row outside
# the position-identity model. The COALESCE on position_type
# preserves an explicit 'single_leg' value (no-op) while assigning
# 'single_leg' to fully-NULL rows. Spread rows (position_type='spread')
# remain skipped via the AND clause.
#
# Predicate now matches detect_trades_order_id_duplicates' scope:
# every row in (NULL ∪ single_leg) gets touched. Preflight runs
# BEFORE BACKFILL (see _ensure_db ordering below); if preflight
# passes, no row this UPDATE moves into single_leg scope can
# collide. A failure here therefore signals a bug (preflight
# missed a case) and should raise loudly rather than be swallowed.
_BACKFILL_SQL = (
    "UPDATE trades "
    "SET position_id = COALESCE(position_uid, symbol), "
    "    position_type = COALESCE(position_type, 'single_leg') "
    "WHERE position_id IS NULL "
    "  AND (position_type IS NULL OR position_type = 'single_leg')"
)


# ── Exceptions ──────────────────────────────────────────────────────────────


class TradeLoggerIdentityConflict(RuntimeError):
    """Raised by ``TradeLogger.log`` when an UPSERT would change an
    identity-class column (currently ``position_uid``) from one
    non-null value to a different non-null value.

    Foundation §6.4 invariant: a broker ``order_id`` belongs to
    exactly one position lifecycle row. A log() call that arrives
    with a different position_uid for an existing row indicates the
    caller is wrong about which lifecycle owns the order. Refusing
    the write — rather than silently keeping the old value or
    silently clobbering it — surfaces the bug at the point where
    it can be diagnosed.
    """


# ── Trade record ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class TradeRecord:
    """One row in the trades table — built from a RiskDecision + OrderResult."""

    timestamp: str
    symbol: str
    side: str
    qty: float
    avg_fill_price: float | None
    order_id: str | None
    strategy: str
    reason: str
    stop_price: float
    entry_reference_price: float | None
    modeled_slippage_bps: float | None
    realized_slippage_bps: float | None
    order_type: str
    status: str
    requested_qty: float
    filled_qty: float
    initial_stop_loss: float | None = None
    initial_risk_per_share: float | None = None
    initial_risk_dollars: float | None = None
    # PLAN 11.54 — intended risk budget at sizing time.
    risk_budget_dollars: float | None = None
    # PLAN 11.48 — decision-time risk after rounding/caps, plus the
    # stable name of the cap that reduced it (if any).
    approved_risk_dollars: float | None = None
    risk_clip_kind: str | None = None
    applied_size_multiplier: float | None = None
    realized_pnl: float | None = None
    r_multiple: float | None = None
    entry_timestamp: str | None = None
    exit_timestamp: str | None = None
    position_id: str | None = None
    # REQUIRED (PLAN 11.51). Keyword-only so it can carry no default
    # without being reordered ahead of the fields above.
    #
    # The trades UPSERT targets a PARTIAL unique index predicated on
    # `position_type = 'single_leg'`. A partial index does not cover rows
    # failing its predicate, so a row written with NULL here misses the
    # conflict entirely: no error, no constraint violation, no log line —
    # the INSERT simply succeeds as a SECOND row for an order_id that
    # already exists, and both flow into replay, P&L attribution and
    # slippage aggregates.
    #
    # It bites when the substrate wrote first (`apply_order_event` always
    # sets it) and a later `TradeLogger.log()` omits it. Demonstrated
    # 2026-07-31: a fixture without this field produced two `broker-entry`
    # rows. Production has never been hit — all five writers set it — so
    # the exposure was always a FUTURE writer forgetting, which an
    # optional field gave no feedback about. Removing the default makes
    # forgetting impossible; `log()` additionally rejects an explicit None.
    position_type: str = field(kw_only=True)
    # Operator Controls Phase A — immutable per-lifecycle ID. Optional
    # because exit/close records built without an entry-side lifecycle
    # reference can still log; the broker entry path passes it through
    # from `engine.lifecycle.new_position_uid()`.
    position_uid: str | None = None
    # Slippage unification — see docs/slippage_unification_design.md.
    # Populated per-codepath by writers over Phase 1. Legacy columns
    # (modeled_slippage_bps / realized_slippage_bps) continue to
    # dual-write until consumers migrate in Phase 2.
    slippage_benchmark_price: float | None = None
    slippage_benchmark_kind: SlippageBenchmarkKind | None = None
    slippage_benchmark_timestamp: str | None = None
    slippage_measurement_quality: SlippageMeasurementQuality | None = None
    slippage_measurement_version: int | None = None
    slippage_signed_bps: float | None = None
    slippage_adverse_bps: float | None = None
    stop_trigger_price: float | None = None

    def as_dict(self) -> dict:
        """Column-ordered dict (same interface as before migration)."""
        return {col: getattr(self, col) for col in TRADE_COLUMNS}


# ── TradeLogger ─────────────────────────────────────────────────────────────


class TradeLogger:
    """
    Appends trade records to a SQLite database.

    Usage (from engine):
        trade_logger = TradeLogger()
        record = trade_logger.build_record(decision, result)
        trade_logger.log(record)
    """

    def __init__(self, path: str | None = None) -> None:
        self._path = path or settings.TRADE_LOG_DB
        self._conn: sqlite3.Connection | None = None

    @property
    def path(self) -> str:
        """Public accessor for the trade DB path. Used by the spread
        close path (§10.7 fix-up R3) to pass to ``SpreadExecutionWorker``
        for synchronous, durable substrate writes from the worker
        thread (closing the crash-between-submit-and-drain gap that
        the in-memory queue could not).
        """
        return self._path

    def _ensure_db(self) -> sqlite3.Connection:
        """Create the database and table if they don't exist yet.

        Defect 3 fix (slippage unification follow-up): the bootstrap
        path runs many ALTER TABLE and CREATE TABLE statements. SQLite
        auto-commits each one, so partial failure can leave the file
        with some new columns / tables and not others. To avoid
        publishing a half-migrated connection that the next caller
        would then reuse without retry, we work on a *local* `conn`
        and only assign `self._conn` once every bootstrap step has
        succeeded. On any exception we close the local connection and
        re-raise so the next call retries from scratch.
        """
        if self._conn is not None:
            return self._conn
        os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
        # PR-65 review F3: revert to check_same_thread=True (the
        # default). Sharing a single connection across cycle-thread
        # writes (trades, position_lifecycle) and heartbeat-thread
        # writes (operator_commands) puts both threads into the same
        # implicit transaction — commit from either flushes both
        # threads' changes and could roll back the other on error.
        # Disjoint TABLES does not make a shared CONNECTION
        # transaction-safe. The operator queue store now opens its
        # own dedicated connection (see engine.trader.__init__) so
        # this connection stays single-threaded.
        conn = sqlite3.connect(self._path)
        try:
            # Order lifecycle foundation (PR #59 §6.2 / R13-G1): SQLite
            # does NOT enforce FOREIGN KEY constraints by default — they
            # are declared in the schema but advisory unless this PRAGMA
            # is executed on every connection that opens the database.
            # Must run BEFORE any DDL or DML so the FKs declared by the
            # position_lifecycle_orders schema (and option_trailing_stops
            # once that migration lands) are enforced from the first
            # statement onward.
            conn.execute("PRAGMA foreign_keys = ON;")
            # Retained for older migration queries and diagnostics.
            conn.create_function("OWNER_KEY", 1, owner_key_for, deterministic=True)
            conn.execute(_CREATE_TABLE_SQL)
            existing = {
                row[1]
                for row in conn.execute("PRAGMA table_info(trades)").fetchall()
            }
            for column, col_type in _MIGRATION_COLUMNS.items():
                if column not in existing:
                    conn.execute(
                        f"ALTER TABLE trades ADD COLUMN {column} {col_type}"
                    )
            # Operator Controls Phase A — position_lifecycle and
            # position_lifecycle_legs. Created by the same migration path
            # so all schema lives behind one connection bootstrap. Local
            # import keeps `engine.lifecycle` standalone-importable; this
            # is the only place that pulls the DDL constants.
            from engine.lifecycle import (
                _CREATE_POSITION_LIFECYCLE_SQL,
                _CREATE_POSITION_LIFECYCLE_LEGS_SQL,
                _CREATE_POSITION_LIFECYCLE_INDEXES_SQL,
                _CREATE_POSITION_LIFECYCLE_POLICY_TRIGGERS_SQL,
            )
            conn.execute(_CREATE_POSITION_LIFECYCLE_SQL)
            conn.execute(_CREATE_POSITION_LIFECYCLE_LEGS_SQL)
            lifecycle_columns = {
                row[1]
                for row in conn.execute(
                    "PRAGMA table_info(position_lifecycle)"
                ).fetchall()
            }
            for column, definition in {
                "sizing_model": "TEXT",
                "protection_model": "TEXT",
                "approved_notional_dollars": "REAL",
                "stated_leverage_multiplier": "REAL",
                "stress_exposure_multiplier": "REAL",
                "stated_effective_exposure_dollars": "REAL",
                "stress_effective_exposure_dollars": "REAL",
                "strategy_version": "TEXT",
                "strategy_config_hash": "TEXT",
                "bot_git_commit": "TEXT",
                "entry_regime": "TEXT",
            }.items():
                if column not in lifecycle_columns:
                    conn.execute(
                        f"ALTER TABLE position_lifecycle ADD COLUMN "
                        f"{column} {definition}"
                    )
            # Existing single-leg positions fail safe to stopped protection.
            # Defined-loss spreads are structural exceptions; no ticker or
            # strategy-name inference participates in this migration.
            conn.execute(
                "UPDATE position_lifecycle SET "
                "sizing_model = CASE WHEN position_type = 'spread' "
                "THEN 'defined_max_loss' ELSE 'stop_distance' END, "
                "protection_model = CASE WHEN position_type = 'spread' "
                "THEN 'signal_exit_only' ELSE 'broker_stop' END, "
                "stated_leverage_multiplier = "
                "COALESCE(stated_leverage_multiplier, 1.0), "
                "stress_exposure_multiplier = "
                "COALESCE(stress_exposure_multiplier, 1.0) "
                "WHERE sizing_model IS NULL OR protection_model IS NULL "
                "OR stated_leverage_multiplier IS NULL "
                "OR stress_exposure_multiplier IS NULL"
            )
            # Single-leg options now reserve the exact OCC contract as their
            # broker ownership key. The immutable position_uid remains their
            # logical identity. This migration is deterministic and does not
            # invent ownership: position_lifecycle.symbol already stores the
            # exact contract selected for every row.
            conn.execute(
                "UPDATE position_lifecycle SET owner_key = symbol "
                "WHERE position_type = 'single_leg' "
                "AND OWNER_KEY(symbol) != symbol AND owner_key != symbol"
            )
            for trigger_sql in _CREATE_POSITION_LIFECYCLE_POLICY_TRIGGERS_SQL:
                conn.execute(trigger_sql)
            for index_sql in _CREATE_POSITION_LIFECYCLE_INDEXES_SQL:
                conn.execute(index_sql)
            # Strategy graduation phase 2 — forward-only cohort marks. The
            # report opens the database read-only, so collection schema must
            # be installed here with the rest of the runtime bootstrap.
            from reporting.graduation_marks import (
                _CREATE_STRATEGY_DAILY_MARKS_INDEXES_SQL,
                _CREATE_STRATEGY_DAILY_MARKS_SQL,
            )
            conn.execute(_CREATE_STRATEGY_DAILY_MARKS_SQL)
            for index_sql in _CREATE_STRATEGY_DAILY_MARKS_INDEXES_SQL:
                conn.execute(index_sql)
            # Order lifecycle foundation (PR #59): per-order substrate.
            # Same migration scaffolding pattern as the position_lifecycle
            # DDL above; the local import keeps engine.lifecycle_orders
            # standalone-importable without pulling in reporting/logger.
            from engine.lifecycle_orders import (
                _CREATE_POSITION_LIFECYCLE_ORDERS_SQL,
                _CREATE_POSITION_LIFECYCLE_ORDERS_INDEXES_SQL,
                _CREATE_POSITION_LIFECYCLE_ORDERS_POLICY_TRIGGERS_SQL,
                _UNIQ_ONE_ACTIVE_POSITION_PER_OWNER_KEY_SQL,
                _UNIQ_TRADES_ORDER_ID_SINGLE_LEG_SQL,
                run_preflight_or_raise,
            )
            conn.execute(_CREATE_POSITION_LIFECYCLE_ORDERS_SQL)
            order_columns = {
                row[1]
                for row in conn.execute(
                    "PRAGMA table_info(position_lifecycle_orders)"
                ).fetchall()
            }
            for column, definition in {
                "entry_reference_price": "REAL",
                "stop_anchor": "TEXT NOT NULL DEFAULT 'reference'",
                "sizing_model": "TEXT",
                "protection_model": "TEXT",
                "approved_notional_dollars": "REAL",
                "risk_budget_dollars": "REAL",
                "approved_risk_dollars": "REAL",
                "risk_clip_kind": "TEXT",
                "applied_size_multiplier": "REAL",
                "stated_leverage_multiplier": "REAL",
                "stress_exposure_multiplier": "REAL",
                "stated_effective_exposure_dollars": "REAL",
                "stress_effective_exposure_dollars": "REAL",
            }.items():
                if column not in order_columns:
                    conn.execute(
                        f"ALTER TABLE position_lifecycle_orders ADD COLUMN "
                        f"{column} {definition}"
                    )
            conn.execute(
                "UPDATE position_lifecycle_orders AS orders SET "
                "sizing_model = (SELECT lifecycle.sizing_model FROM "
                "position_lifecycle AS lifecycle WHERE "
                "lifecycle.position_uid = orders.position_uid), "
                "protection_model = (SELECT lifecycle.protection_model FROM "
                "position_lifecycle AS lifecycle WHERE "
                "lifecycle.position_uid = orders.position_uid), "
                "stated_leverage_multiplier = COALESCE("
                "stated_leverage_multiplier, 1.0), "
                "stress_exposure_multiplier = COALESCE("
                "stress_exposure_multiplier, 1.0) "
                "WHERE role IN ('entry_primary', 'entry_residual') "
                "AND (sizing_model IS NULL OR protection_model IS NULL "
                "OR stated_leverage_multiplier IS NULL "
                "OR stress_exposure_multiplier IS NULL)"
            )
            for trigger_sql in (
                _CREATE_POSITION_LIFECYCLE_ORDERS_POLICY_TRIGGERS_SQL
            ):
                conn.execute(trigger_sql)
            for index_sql in _CREATE_POSITION_LIFECYCLE_ORDERS_INDEXES_SQL:
                conn.execute(index_sql)
            # Migration preflight (PR #59 §12.2 / R7-P1b / R9-P1c,
            # PR #60 commit 7 review).
            #
            # Detect pre-existing duplicate rows that would block the new
            # partial UNIQUE indexes — two dimensions:
            #   - uniq_one_active_position_per_owner_key on position_lifecycle
            #   - uniq_trades_order_id_single_leg on trades
            # If either fires, raise MigrationDuplicatesFound — fatal
            # startup precondition; the operator must run
            # scripts/migrate_dedupe_trades.py and retry. The bot does
            # NOT continue in a partial-migration / legacy mode; that
            # would let foundation writer code create more duplicates
            # or produce silently wrong rollups.
            #
            # Preflight runs BEFORE _BACKFILL_SQL — the BACKFILL changes
            # position_type from NULL to 'single_leg' on legacy rows,
            # which would bring duplicate order_ids into the unique
            # scope. detect_trades_order_id_duplicates anticipates that
            # transition by scanning (position_type NULL or single_leg)
            # rows up front so the operator sees the full conflict
            # surface before any data is mutated.
            run_preflight_or_raise(conn)
            # 11.27: backfill position_id/position_type on pre-existing
            # rows, then ensure the lookup index exists. Plain UPDATE
            # (not UPDATE OR IGNORE) — preflight above guarantees no
            # conflicts here; any IntegrityError signals a bug in
            # detect_trades_order_id_duplicates and must raise loudly.
            conn.execute(_BACKFILL_SQL)
            conn.execute(
                "UPDATE trades SET position_id = position_uid "
                "WHERE position_type = 'single_leg' "
                "AND position_uid IS NOT NULL "
                "AND OWNER_KEY(symbol) != symbol "
                "AND position_id != position_uid"
            )
            # PLAN 11.58(b): zero is never a valid price. Older writers used
            # it for "unknown", which survives IS NOT NULL checks and looks
            # like real data. Normalize only the sentinel to NULL; do not
            # infer or backfill any price.
            conn.execute(
                "UPDATE trades SET entry_reference_price = NULL "
                "WHERE entry_reference_price = 0.0"
            )
            # MLEG combo fills expose net economics, not individual long-leg
            # fills. Their historical zero fill is the same missing-value
            # sentinel and is safe to normalize within spread rows only.
            conn.execute(
                "UPDATE trades SET avg_fill_price = NULL "
                "WHERE position_type = 'spread' AND avg_fill_price = 0.0"
            )
            conn.execute(_POSITION_ID_INDEX_SQL)
            conn.execute(_POSITION_UID_INDEX_SQL)
            # Lifecycle P&L is a projection of durable trade rows. A
            # substrate stop fill historically recomputed the parent before
            # `log_stop_fill` committed the realized amount, leaving the
            # parent stale (most visibly after an operator partial reduction
            # followed by a final stop). Repair only parents that have at
            # least one explicit realized-P&L row; legacy parents without an
            # authoritative trade value are deliberately left untouched.
            conn.execute(
                "UPDATE position_lifecycle SET net_realized_pnl = ("
                "SELECT COALESCE(SUM(t.realized_pnl), 0.0) FROM trades AS t "
                "WHERE t.position_uid = position_lifecycle.position_uid"
                ") WHERE EXISTS (SELECT 1 FROM trades AS t "
                "WHERE t.position_uid = position_lifecycle.position_uid "
                "AND t.realized_pnl IS NOT NULL)"
            )
            # 11.10c: signal-lifecycle counter table for the Strategy Health
            # Monitor. Local import avoids a circular dependency
            # (strategies.health.* can import reporting.logger types).
            from strategies.health.lifecycle import _CREATE_LIFECYCLE_TABLE_SQL
            conn.execute(_CREATE_LIFECYCLE_TABLE_SQL)
            # Position-level partial unique index added to the existing
            # position_lifecycle table — durable cross-position
            # duplicate-entry prevention per PR #59 §6.2 / R6-1 / R8-3.
            # See engine/lifecycle_orders.py for the discussion of why
            # 'error' is included in the WHERE clause.
            conn.execute(_UNIQ_ONE_ACTIVE_POSITION_PER_OWNER_KEY_SQL)
            # trades dedup key per PR #59 §6.5 (R5-C1 + R5-C2).
            # Scoped to single-leg rows so log_spread_fill's deliberate
            # two-leg-rows-per-combo-order_id pattern continues to work.
            # Predicate must match the ON CONFLICT clause inside
            # apply_order_event exactly (R5-C2 partial-index alignment).
            conn.execute(_UNIQ_TRADES_ORDER_ID_SINGLE_LEG_SQL)
            from engine.option_trailing import (
                _CREATE_OPTION_TRAILING_STOPS_SQL,
                _OPTION_TRAILING_STOPS_INDEXES_SQL,
                _ensure_lifecycle_order_id_column,
            )
            conn.execute(_CREATE_OPTION_TRAILING_STOPS_SQL)
            # PR #59 §10.4: idempotent ALTER ADD for legacy tables
            # created before lifecycle_order_id existed. Must run BEFORE
            # the index creation below so the new partial index can be
            # built against the new column on pre-existing DBs.
            _ensure_lifecycle_order_id_column(conn)
            for index_sql in _OPTION_TRAILING_STOPS_INDEXES_SQL:
                conn.execute(index_sql)
            # Operator Controls Phase A PR-2 — operator_commands queue.
            # Same migration scaffolding; local import keeps
            # engine.operator_queue independently importable.
            from engine.operator_queue import (
                _CREATE_OPERATOR_COMMANDS_SQL,
                _CREATE_OPERATOR_COMMANDS_INDEXES_SQL,
            )
            conn.execute(_CREATE_OPERATOR_COMMANDS_SQL)
            for index_sql in _CREATE_OPERATOR_COMMANDS_INDEXES_SQL:
                conn.execute(index_sql)
            conn.commit()
        except Exception:
            # Bootstrap failed — close the partially-prepared connection
            # so the next _ensure_db() call retries cleanly rather than
            # returning a poisoned cached handle that's missing columns
            # or tables.
            try:
                conn.close()
            except Exception:
                pass
            raise
        self._conn = conn
        return self._conn

    def close(self) -> None:
        """Close the database connection."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def build_record(
        self,
        decision,  # RiskDecision
        result,    # OrderResult
        *,
        modeled_price: float | None = None,
        position_uid: str | None = None,
        record_slippage: bool = True,
        timestamp_override: datetime | None = None,
        benchmark_kind: SlippageBenchmarkKind | None = None,
        measurement_quality: SlippageMeasurementQuality | None = None,
    ) -> TradeRecord:
        """
        Build a TradeRecord from a RiskDecision + OrderResult.

        `modeled_price` is the arrival-price benchmark for execution-quality
        slippage measurement — the NBBO midpoint at order submission. The
        engine fetches this via ``broker.get_latest_quote_midpoint(symbol)``
        immediately before placing the order. Industry TCA practice
        (Implementation Shortfall framework, Talos/QuestDB references)
        treats arrival price as the canonical pre-trade benchmark, distinct
        from the decision-time price; the latter remains available in
        ``decision.entry_reference_price`` for downstream Implementation-
        Shortfall analysis.

        `record_slippage=False` writes NULL on both slippage columns. Used
        by the recovered-entry-context path in ``engine.trader`` where the
        bot reconstructs an open position whose original arrival quote is
        unrecoverable — recording an honest NULL is correct rather than
        synthesizing a misleading number from the current bar close (the
        Issue A failure mode that produced QCOM's 1205 bps phantom
        slippage on the May 11 recovery row).

        `timestamp_override` exists for recovery / reconciliation writes.
        When broker history gives us the original execution time
        (typically Alpaca ``filled_at``), we should preserve that broker
        timestamp instead of stamping "time of reconstruction", which would
        make recovered rows look like after-the-fact fills.
        """
        # ── Slippage unification (Phase 2) ──
        # Legacy `modeled_slippage_bps` / `realized_slippage_bps` are
        # no longer written. Phase 1 wrote them in parallel to the new
        # taxonomy as a migration safety net; with Phase 2 consumers
        # (health / risk / calibration / dashboard / pnl) reading the
        # new columns directly, the dual-write is removed and new
        # rows write NULL on the legacy columns. Historical row
        # cleanup is Phase 3.
        is_market_order = decision.order_type.value == "market"
        # Default benchmark_kind / quality inference preserves current
        # behavior when callers don't pass explicit values. Engine call
        # sites tag rows with the precise kind (arrival_midpoint vs
        # fallback_latest_close) where they know the answer.
        new_benchmark_price: float | None = None
        new_benchmark_kind: SlippageBenchmarkKind
        new_benchmark_timestamp: str | None = None
        new_quality: SlippageMeasurementQuality
        new_signed_bps: float | None = None
        new_adverse_bps: float | None = None

        if not record_slippage:
            # No metric is computed, but the caller may still want to
            # tag the row's measurement_quality (e.g. 'recovered' for
            # codepath §8 reconstructed entries) so downstream consumers
            # can isolate reconstruction rows from honest live measurements.
            new_benchmark_kind = "unavailable"
            new_quality = measurement_quality or "unavailable"
        elif not is_market_order:
            # Limit orders: passive fills are not measured against an
            # arrival-price benchmark — see build_record docstring.
            new_benchmark_kind = "limit_price"
            new_quality = "unavailable"
        elif modeled_price is None or modeled_price <= 0:
            # Market order but no benchmark available — honestly unavailable.
            new_benchmark_kind = "unavailable"
            new_quality = "unavailable"
        else:
            # Market order with benchmark — caller may declare arrival vs
            # fallback explicitly; default to arrival_midpoint.
            new_benchmark_kind = benchmark_kind or "arrival_midpoint"
            if measurement_quality is not None:
                new_quality = measurement_quality
            elif new_benchmark_kind == "fallback_latest_close":
                new_quality = "fallback"
            else:
                new_quality = "primary"
            new_benchmark_price = float(modeled_price)
            if (
                result.avg_fill_price is not None
                and new_benchmark_price > 0
            ):
                signed = single_leg_realized_slippage_bps(
                    side=decision.side.value,
                    reference_price=new_benchmark_price,
                    actual_fill_price=result.avg_fill_price,
                )
                new_signed_bps = signed
                new_adverse_bps = max(0.0, signed)
        # PLAN 11.53: record the stop that was actually placed. The broker
        # re-anchors it to the fill on the paths that submit the stop after
        # the entry confirms, so deriving it the same way here keeps the
        # trade row describing the order that really exists.
        #
        # Record the stop the broker actually placed. Do NOT re-derive it
        # from the decision: whether the stop was re-anchored to the fill
        # depends on the execution path, not on the decision. OTO brackets
        # attach the child BEFORE the fill at the reference-derived level;
        # only the fractional and capped-rebuild paths submit it after and
        # re-anchor. Routing is by `math.floor(qty) != qty`, so a MARKET
        # entry that happens to size to whole shares takes the OTO path —
        # inferring here logged 145.05 against a broker child at 145.00,
        # on 9 of the production entries to date.
        #
        # A path that reports is authoritative, and that includes reporting
        # that NO stop exists: a fractional entry under one whole share
        # cannot have one (Alpaca stops require whole shares), and a
        # rejected stop submission leaves the position unprotected until
        # `_repair_missing_protective_stops` catches it. Recording the
        # decision's intended level for those rows would state that
        # protection exists when it does not — so they get NULL, and the
        # risk basis below falls away with it. Only an unreporting path
        # (legacy callers, recovery rows) uses the decision fallback.
        initial_stop_loss: float | None
        if getattr(result, "stop_placement_reported", False):
            placed = result.placed_stop_price
            initial_stop_loss = (
                float(placed) if placed is not None and placed > 0 else None
            )
        else:
            initial_stop_loss = float(decision.stop_price)
        # Risk per share is the distance from where we actually got in to
        # where the stop actually sits. Derived from the two values above
        # rather than from `reference − stop`, which describes neither on
        # a STOP_LIMIT entry: sizing there divides by `limit − stop` (the
        # worst permitted fill) while the real room is `fill − stop`. AAPL
        # 2026-07-28 had all three differ — 29.20 sized, 18.81 actual,
        # 16.19 recorded — so its r_multiple was computed against a number
        # that described nothing.
        #
        # For MARKET entries this is unchanged: the stop is re-anchored to
        # `fill − k×ATR`, so `fill − stop` is exactly the k×ATR offset the
        # old expression produced.
        #
        # No stop means no defined risk-to-stop, so these stay NULL rather
        # than being filled from the decision's intent. r_multiple is then
        # NULL too, which is correct: you cannot express a loss in units of
        # a risk that was never bounded.
        _fill_for_risk = result.avg_fill_price
        initial_risk_per_share: float | None
        if initial_stop_loss is None:
            initial_risk_per_share = None
        elif _fill_for_risk is not None and float(_fill_for_risk) > 0:
            initial_risk_per_share = abs(
                float(_fill_for_risk) - initial_stop_loss
            )
        else:
            initial_risk_per_share = max(
                0.0,
                float(decision.entry_reference_price) - float(decision.stop_price),
            )
        multiplier = _contract_multiplier(decision.symbol)
        initial_risk_dollars = (
            None
            if initial_risk_per_share is None
            else initial_risk_per_share
            * risk_basis_qty(result.filled_qty)
            * multiplier
        )
        # A zero basis means nothing filled, so no risk was carried. Record
        # NULL, not 0.0 — a zero stored in a REAL column survives IS NOT NULL
        # guards and reads as a real measurement (PLAN 11.58(b)).
        if initial_risk_dollars is not None and initial_risk_dollars <= 0:
            initial_risk_dollars = None
        timestamp_dt = timestamp_override or datetime.now(timezone.utc)
        now_iso = timestamp_dt.astimezone(timezone.utc).isoformat()
        if new_benchmark_price is not None:
            new_benchmark_timestamp = now_iso

        return TradeRecord(
            timestamp=now_iso,
            symbol=decision.symbol,
            side=decision.side.value,
            qty=result.filled_qty,
            avg_fill_price=result.avg_fill_price,
            order_id=result.order_id,
            strategy=decision.strategy_name,
            reason=decision.reason,
            stop_price=decision.stop_price,
            entry_reference_price=decision.entry_reference_price,
            modeled_slippage_bps=None,
            realized_slippage_bps=None,
            order_type=decision.order_type.value,
            status=result.status.value,
            requested_qty=result.requested_qty,
            filled_qty=result.filled_qty,
            initial_stop_loss=initial_stop_loss,
            initial_risk_per_share=initial_risk_per_share,
            initial_risk_dollars=initial_risk_dollars,
            # PLAN 11.54 — the intended risk budget, recorded so
            # "deployed risk as % of budget" stays answerable later.
            # Duck-typed boundary (no risk.manager import here); legacy
            # callers without the field record NULL, which is honest.
            risk_budget_dollars=getattr(decision, "risk_budget_dollars", None),
            approved_risk_dollars=getattr(
                decision, "approved_risk_dollars", None
            ),
            risk_clip_kind=getattr(decision, "risk_clip_kind", None),
            applied_size_multiplier=getattr(
                decision, "applied_size_multiplier", None
            ),
            realized_pnl=None,
            r_multiple=None,
            entry_timestamp=now_iso,
            exit_timestamp=None,
            position_id=(
                position_uid
                if position_uid and _OCC_OPTION_SYMBOL.fullmatch(decision.symbol)
                else decision.symbol
            ),
            position_type="single_leg",
            position_uid=position_uid,
            slippage_benchmark_price=new_benchmark_price,
            slippage_benchmark_kind=new_benchmark_kind,
            slippage_benchmark_timestamp=new_benchmark_timestamp,
            slippage_measurement_quality=new_quality,
            slippage_measurement_version=(
                ARRIVAL_MIDPOINT_CONTRACT_VERSION
                if new_benchmark_kind == "arrival_midpoint"
                and is_execution_quality_measurement(
                    new_benchmark_kind,
                    new_quality,
                    ARRIVAL_MIDPOINT_CONTRACT_VERSION,
                )
                else None
            ),
            slippage_signed_bps=(
                round(new_signed_bps, 2) if new_signed_bps is not None else None
            ),
            slippage_adverse_bps=(
                round(new_adverse_bps, 2) if new_adverse_bps is not None else None
            ),
        )

    def build_close_record(
        self,
        result,    # OrderResult from close_position
        *,
        strategy_name: str,
        modeled_price: float | None,
        benchmark_kind: SlippageBenchmarkKind | None = None,
        measurement_quality: SlippageMeasurementQuality | None = None,
        timestamp_override: datetime | None = None,
        reason: str = "exit signal",
        position_uid: str | None = None,
        is_full_close: bool | None = None,
    ) -> TradeRecord:
        """
        Build a TradeRecord for a position close (exit). Closes don't have
        a RiskDecision — they come from the strategy exit signal directly.

        `benchmark_kind` lets the caller declare which kind of benchmark
        ``modeled_price`` represents. Defaults to ``unavailable`` (safe
        — never fabricates a benchmark claim) after the Defect 1 fix.
        Real callers declare honestly:

          - ``_finish_close_single_leg`` (codepath §3): equity exits pass
            ``arrival_midpoint`` / ``primary`` when the NBBO midpoint
            captured immediately before submit resolves, and
            ``fallback_latest_close`` / ``fallback`` when it doesn't
            (one-sided book, API failure) — in that case ``modeled_price``
            is the latest bar close, which measures market drift rather
            than fill quality. Option exits pass ``unavailable`` /
            ``unavailable`` because ``modeled_price`` is the fill price
            itself, which yields a structural zero-slippage measurement.
          - ``_close_fractional_residual_position`` (codepath §7):
            ``unavailable`` / ``unavailable`` because the close_price
            fallback chain is not a slippage benchmark.

        Phase 2: legacy `modeled_slippage_bps` / `realized_slippage_bps`
        are no longer written. The new taxonomy columns
        (`slippage_*`) are the sole source of truth.
        """
        context = self._read_latest_open_entry_context(
            symbol=result.symbol,
            strategy=strategy_name,
        )
        timestamp_dt = timestamp_override or datetime.now(timezone.utc)
        now_iso = timestamp_dt.astimezone(timezone.utc).isoformat()
        realized_pnl = None
        r_multiple = None
        initial_stop_loss = None
        initial_risk_per_share = None
        initial_risk_dollars = None
        entry_timestamp = None
        multiplier = _contract_multiplier(result.symbol)
        if context is not None:
            initial_stop_loss = context["initial_stop_loss"]
            initial_risk_per_share = context["initial_risk_per_share"]
            entry_timestamp = context["entry_timestamp"]
        if initial_risk_per_share is None or entry_timestamp is None:
            # Same ordering-independent fallback as `log_stop_fill`. The
            # normal signal-exit path writes this row before the stream
            # event lands, so `context` is populated — but the recovery
            # paths dispatch from the substrate *after* apply_order_event
            # has persisted the row, and there the open-state replay nets
            # to zero. See `read_entry_context_by_uid`.
            recovered = self.read_entry_context_by_uid(
                position_uid, exclude_order_id=result.order_id,
            )
            if recovered is not None:
                got = []
                if initial_risk_per_share is None and (
                    recovered["initial_risk_per_share"] is not None
                ):
                    initial_stop_loss = recovered["initial_stop_loss"]
                    initial_risk_per_share = recovered["initial_risk_per_share"]
                    got.append("risk basis")
                if entry_timestamp is None and recovered["entry_timestamp"]:
                    entry_timestamp = recovered["entry_timestamp"]
                    got.append("entry timestamp")
                if got:
                    logger.info(
                        f"{result.symbol} [{strategy_name}] "
                        f"build_close_record: {' + '.join(got)} recovered by "
                        f"position_uid={position_uid} (open-state replay "
                        f"saw the position as flat)"
                    )
        if initial_risk_per_share is not None:
            initial_risk_dollars = (
                float(initial_risk_per_share)
                * float(result.filled_qty or 0)
                * multiplier
            )
        entry_basis = self._resolve_entry_fill_basis(
            symbol=result.symbol,
            strategy=strategy_name,
            context=context,
            position_uid=position_uid,
            caller="build_close_record",
        )
        if result.avg_fill_price is not None and entry_basis is not None:
            realized_pnl = (
                (float(result.avg_fill_price) - entry_basis)
                * float(result.filled_qty or 0)
                * multiplier
            )
            if initial_risk_dollars and initial_risk_dollars > 0:
                r_multiple = realized_pnl / initial_risk_dollars

        # ── Slippage unification (Phase 1) ──
        # Default kind = 'unavailable' is the safe behavior — no caller
        # gets a fabricated 'arrival_midpoint' tag if it forgot to
        # declare what kind of price it passed. The real exit caller
        # (`_finish_close_single_leg`) declares 'arrival_midpoint' for
        # equities when the pre-submit NBBO fetch resolves and
        # 'fallback_latest_close' when it doesn't, and 'unavailable' for
        # options; the fractional residual cleanup declares
        # 'unavailable'. See codepaths §3, §7 in
        # docs/slippage_unification_design.md.
        new_benchmark_price: float | None = None
        new_benchmark_kind: SlippageBenchmarkKind = benchmark_kind or "unavailable"
        new_benchmark_timestamp: str | None = None
        new_quality: SlippageMeasurementQuality
        new_signed_bps: float | None = None
        new_adverse_bps: float | None = None

        if (
            new_benchmark_kind == "unavailable"
            or modeled_price is None
            or modeled_price <= 0
        ):
            new_benchmark_kind = "unavailable"
            new_quality = measurement_quality or "unavailable"
        else:
            new_quality = measurement_quality or (
                "fallback"
                if new_benchmark_kind == "fallback_latest_close"
                else "primary"
            )
            new_benchmark_price = float(modeled_price)
            new_benchmark_timestamp = now_iso
            if result.avg_fill_price is not None:
                signed = single_leg_realized_slippage_bps(
                    side="sell",
                    reference_price=new_benchmark_price,
                    actual_fill_price=result.avg_fill_price,
                )
                new_signed_bps = signed
                new_adverse_bps = max(0.0, signed)

        trade_status = (
            "partial" if is_full_close is False else result.status.value
        )
        return TradeRecord(
            timestamp=now_iso,
            symbol=result.symbol,
            side="sell",
            qty=result.filled_qty,
            avg_fill_price=result.avg_fill_price,
            order_id=result.order_id,
            strategy=strategy_name,
            reason=reason,
            stop_price=0.0,
            entry_reference_price=(
                float(modeled_price)
                if modeled_price is not None and modeled_price > 0
                else None
            ),
            modeled_slippage_bps=None,
            realized_slippage_bps=None,
            order_type="market",
            # Order completion and position completion are different facts.
            # A reduce order can be fully filled while its parent position
            # remains open; persist the latter as semantic status='partial'
            # so restart accounting does not count a completed round trip.
            status=trade_status,
            requested_qty=result.requested_qty,
            filled_qty=result.filled_qty,
            initial_stop_loss=initial_stop_loss,
            initial_risk_per_share=initial_risk_per_share,
            initial_risk_dollars=initial_risk_dollars,
            realized_pnl=realized_pnl,
            r_multiple=r_multiple,
            entry_timestamp=entry_timestamp,
            exit_timestamp=now_iso,
            position_id=(
                position_uid
                if position_uid and _OCC_OPTION_SYMBOL.fullmatch(result.symbol)
                else result.symbol
            ),
            position_type="single_leg",
            # PR #56 R1: persist position_uid so restart reconstruction
            # of the allocator's trade-count dedup state matches live
            # behavior. Caller passes None on legacy paths where no
            # lifecycle row exists for this position.
            position_uid=position_uid,
            slippage_benchmark_price=new_benchmark_price,
            slippage_benchmark_kind=new_benchmark_kind,
            slippage_benchmark_timestamp=new_benchmark_timestamp,
            slippage_measurement_quality=new_quality,
            slippage_measurement_version=(
                ARRIVAL_MIDPOINT_CONTRACT_VERSION
                if new_benchmark_kind == "arrival_midpoint"
                and is_execution_quality_measurement(
                    new_benchmark_kind,
                    new_quality,
                    ARRIVAL_MIDPOINT_CONTRACT_VERSION,
                )
                else None
            ),
            slippage_signed_bps=(
                round(new_signed_bps, 2) if new_signed_bps is not None else None
            ),
            slippage_adverse_bps=(
                round(new_adverse_bps, 2) if new_adverse_bps is not None else None
            ),
        )

    # UPSERT column policy. Four groups (refined PR #60 round 3
    # fix F finding):
    #
    #  - Immutable (handled directly in the loop below): order_id,
    #    position_type. Identity columns; never reassigned.
    #
    #  - PRESERVE-FIRST-NON-NULL via COALESCE(trades.<col>,
    #    excluded.<col>) — provenance / audit / set-once columns
    #    (``_UPSERT_COALESCE_COLUMNS``). A sparse later record
    #    (cycle reconciliation, restart reconstruction) must NOT
    #    erase a populated value with NULL. First write wins; later
    #    NULLs are absorbed.
    #
    #  - LATEST-NON-NULL via COALESCE(excluded.<col>, trades.<col>)
    #    — computed accounting that legitimately updates over the
    #    lifetime of an order (realized_pnl / r_multiple /
    #    realized_slippage_bps / slippage_signed_bps /
    #    slippage_adverse_bps). The newest non-null observation
    #    wins; an incoming NULL is absorbed rather than clobbering
    #    a populated value. This is the round-3 reviewer's correct
    #    distinction from the PRESERVE bucket — these columns DO
    #    advance, but only on real observations.
    #
    #  - Default: excluded.<col> — broker-cumulative state where
    #    the newest observation is always authoritative even if
    #    it's NULL (filled_qty / avg_fill_price / status).
    #
    # The PRESERVE group expanded in PR #60 round 2 (review finding 6)
    # to cover all entry-side risk anchors and the modeled-slippage
    # benchmark, which the prior reviewer correctly noted could be
    # silently zeroed by a downstream sparse write. Round 3 reviewer
    # split off the LATEST-NON-NULL bucket for accounting fields
    # that were still being silently zeroed under the generic
    # excluded.<col> policy.
    # NOTE: `initial_risk_dollars` is deliberately NOT here — see
    # _UPSERT_LATEST_NON_NULL_COLUMNS. It must follow the fills.
    _UPSERT_COALESCE_COLUMNS = frozenset({
        # Slippage unification provenance (Phase 1 taxonomy).
        "slippage_benchmark_price",
        "slippage_benchmark_kind",
        "slippage_benchmark_timestamp",
        "slippage_measurement_quality",
        "slippage_measurement_version",
        # Legacy modeled-slippage benchmark. Captured at submit time
        # from the arrival price; a later cycle-reconciliation log()
        # call without the original benchmark must not zero it.
        "modeled_slippage_bps",
        # Entry-side risk anchors. Set at the entry log() call and
        # are READ-ONLY for downstream consumers (per-trade R-multiple,
        # post-mortem). A later exit log() lacking the entry context
        # would otherwise NULL them out.
        "initial_stop_loss",
        "initial_risk_per_share",
        # PLAN 11.54 — set once at entry from the sizing decision; a
        # later exit log() has no decision and would NULL it out.
        "risk_budget_dollars",
        "approved_risk_dollars",
        "risk_clip_kind",
        "applied_size_multiplier",
        # Entry / exit timestamps anchor the trade-window math in
        # reporting/metrics.py and post_mortem analysis. Set-once at
        # the corresponding lifecycle event.
        "entry_timestamp",
        "exit_timestamp",
        # Stop-trigger price recorded by log_stop_fill when the broker
        # snapshot carries an actual active stop. A later sparse
        # recovery record must not clobber it.
        "stop_trigger_price",
        # Per-fill execution audit identifier captured from Alpaca
        # trade_update payloads. apply_order_event populates it on the
        # first fill; a later sparse record (e.g. cycle reconciliation
        # without the stream payload) must not erase it.
        "execution_id",
    })

    # Columns where a value-to-different-value transition is an
    # identity conflict and must surface loudly rather than silently
    # be kept-or-clobbered. Expanded in PR #60 round 4 review
    # (P2 finding) to cover every column that names what the order
    # IS — round 3 reviewer noted a populated position_id='AAPL'
    # could become NULL after a sparse follow-up. Identity columns
    # belong here, not in the default excluded.<col> bucket.
    #
    # Semantics:
    #   - value→different-value: TradeLoggerIdentityConflict raised
    #     BEFORE the write. Surfaces the caller bug instead of
    #     silently mutating identity.
    #   - NULL→value: allowed (restart-reconstruction fills NULL).
    #   - value→NULL: preserved via the same COALESCE shape used by
    #     _UPSERT_COALESCE_COLUMNS (set-once-and-keep).
    #
    # The set includes every identity / intent column on the trades
    # table. position_uid was already covered (round 2); round 4
    # adds position_id, symbol, side, strategy, order_type, and
    # requested_qty.
    _UPSERT_IDENTITY_CONFLICT_COLUMNS = frozenset({
        "position_uid",
        "position_id",
        "symbol",
        "side",
        "strategy",
        "order_type",
        "requested_qty",
    })

    # Latest-non-null bucket (PR #60 round 3 fix). These are computed
    # accounting fields that legitimately update across multiple
    # log() calls (e.g., realized_pnl recomputed as a partial fill
    # advances) but where an incoming NULL means "I don't have this
    # observation right now" rather than "I am explicitly nulling
    # the value". SQL: ``COALESCE(excluded.<col>, trades.<col>)``.
    _UPSERT_LATEST_NON_NULL_COLUMNS = frozenset({
        "realized_pnl",
        "r_multiple",
        "realized_slippage_bps",
        "slippage_signed_bps",
        "slippage_adverse_bps",
            # Must follow the fills: a partial-fill entry is rewritten by
        # each later fill event, and the final write (completing fill OR
        # cancellation) is the one that stands. PR #105 review.
        "initial_risk_dollars",
})

    def log(self, record: TradeRecord) -> float | None:
        """Write one trade record. Single-leg rows UPSERT on order_id
        (foundation §6.5 — cumulative state per order). Spread legs
        (position_type='spread') and rows with NULL order_id fall
        outside the partial UNIQUE index and append.

        Return the committed realized P&L, including any value preserved by
        the UPSERT.

        Aligned with apply_order_event's UPSERT semantics so the
        legacy log_entry / log_close / log_stop_fill paths and the
        foundation event path produce identical end-state on the
        same order_id.

        UPSERT column policy (refined in PR #60 round 3):

          - Immutable identity (order_id, position_type): never
            reassigned.
          - PRESERVE-FIRST-NON-NULL (``_UPSERT_COALESCE_COLUMNS``):
            provenance + audit + entry-side risk anchors + per-fill
            timestamps. ``COALESCE(trades.<col>, excluded.<col>)`` —
            a sparse later record cannot zero out a populated value.
          - LATEST-NON-NULL (``_UPSERT_LATEST_NON_NULL_COLUMNS``):
            computed accounting that legitimately updates over the
            order's lifetime (realized_pnl, r_multiple, realized
            slippage / signed / adverse bps). ``COALESCE(excluded.
            <col>, trades.<col>)`` — incoming value wins if
            present; incoming NULL is absorbed so a sparse later
            record can't zero the column.
          - Identity conflict (``_UPSERT_IDENTITY_CONFLICT_COLUMNS``):
            ``position_uid``, ``position_id``, ``symbol``, ``side``,
            ``strategy``, ``order_type``, ``requested_qty``.
            A value→different-value transition is a foundation
            invariant violation and raises
            ``TradeLoggerIdentityConflict`` BEFORE the write.
            NULL→value transitions are allowed for restart
            reconstruction.
          - Default (broker cumulative state): ``excluded.<col>`` —
            filled_qty, avg_fill_price, status. Newest observation
            wins even if NULL.
        """
        # Defence in depth. The dataclass stops a writer OMITTING the
        # field; this stops every other way of getting it wrong.
        #
        # Rejecting only None is not enough (review finding on PR #99).
        # The UPSERT applies when `position_type = 'single_leg'`, so ANY
        # value that is not exactly that — 'single-leg', 'single_leg ',
        # 'SINGLE_LEG', 'junk' — falls outside
        # uniq_trades_order_id_single_leg and appends a duplicate row for
        # an order_id that already exists. Reproduced: all four of those
        # produced 2 rows where 'single_leg' produced 1. Same silent
        # corruption as NULL, different bad value.
        #
        # Deliberately NOT normalised (no strip/lower). Coercing a typo
        # would hide the writer's bug; the point is to surface it.
        # VALID_POSITION_TYPES is imported rather than redefined so this
        # cannot drift from `Position`, which already validates the same
        # vocabulary — [`feedback_single_source_of_truth_params`].
        from engine.positions import VALID_POSITION_TYPES

        if record.position_type not in VALID_POSITION_TYPES:
            raise ValueError(
                f"TradeRecord for order_id={record.order_id!r} has "
                f"position_type={record.position_type!r}, which is not one of "
                f"{sorted(VALID_POSITION_TYPES)}. Anything else misses "
                "uniq_trades_order_id_single_leg and duplicates silently "
                "instead of upserting (PLAN 11.51)."
            )
        conn = self._ensure_db()
        d = record.as_dict()
        columns = ", ".join(d.keys())
        placeholders = ", ".join(["?"] * len(d))
        # Single-leg + non-NULL order_id → UPSERT on the partial UNIQUE
        # uniq_trades_order_id_single_leg. Otherwise plain INSERT.
        is_single_leg_with_order_id = (
            record.order_id is not None
            and getattr(record, "position_type", None) == "single_leg"
        )
        if is_single_leg_with_order_id:
            # Pre-write identity-conflict check (finding 6 sub-point).
            # Read whatever's already in the row; if any
            # IDENTITY_CONFLICT_COLUMN holds a non-null value
            # different from what we're about to write, refuse.
            existing = conn.execute(
                "SELECT "
                + ", ".join(self._UPSERT_IDENTITY_CONFLICT_COLUMNS)
                + " FROM trades WHERE order_id = ? "
                "AND position_type = 'single_leg'",
                (record.order_id,),
            ).fetchone()
            if existing is not None:
                for col, existing_val in zip(
                    self._UPSERT_IDENTITY_CONFLICT_COLUMNS, existing,
                ):
                    incoming_val = d.get(col)
                    if (
                        existing_val is not None
                        and incoming_val is not None
                        and existing_val != incoming_val
                    ):
                        raise TradeLoggerIdentityConflict(
                            f"trades row for order_id={record.order_id!r} "
                            f"has {col}={existing_val!r}; refusing to "
                            f"overwrite with {incoming_val!r}. A broker "
                            f"order belongs to exactly one lifecycle row."
                        )

            immutable = {"order_id", "position_type"}
            update_clauses: list[str] = []
            for col in d.keys():
                if col in immutable:
                    continue
                if (
                    col in self._UPSERT_COALESCE_COLUMNS
                    or col in self._UPSERT_IDENTITY_CONFLICT_COLUMNS
                ):
                    # PRESERVE-FIRST-NON-NULL: keep the existing
                    # non-null value if present. The Python-side
                    # check above is what makes the IDENTITY conflict
                    # refuse rather than silently preserve.
                    update_clauses.append(
                        f"{col} = COALESCE(trades.{col}, excluded.{col})"
                    )
                elif col in self._UPSERT_LATEST_NON_NULL_COLUMNS:
                    # LATEST-NON-NULL: a populated incoming value
                    # advances the column; an incoming NULL is
                    # absorbed rather than clobbering the existing
                    # non-null. Computed accounting that updates
                    # across the order's lifetime.
                    update_clauses.append(
                        f"{col} = COALESCE(excluded.{col}, trades.{col})"
                    )
                else:
                    update_clauses.append(f"{col} = excluded.{col}")
            update_set = ", ".join(update_clauses)
            persisted_pnl, = conn.execute(
                f"INSERT INTO trades ({columns}) VALUES ({placeholders}) "
                f"ON CONFLICT(order_id) "
                f"WHERE order_id IS NOT NULL AND position_type = 'single_leg' "
                f"DO UPDATE SET {update_set} RETURNING realized_pnl",
                list(d.values()),
            ).fetchone()
        else:
            conn.execute(
                f"INSERT INTO trades ({columns}) VALUES ({placeholders})",
                list(d.values()),
            )
            persisted_pnl = record.realized_pnl
        conn.commit()
        # Phase 2 slippage unification: log the signed bps from the new
        # taxonomy column (writer-clamped adverse value is available too,
        # but signed carries the price-improvement / adverse distinction
        # operators care about during paper review) plus the benchmark
        # kind + measurement quality so operators can audit the row
        # without cross-referencing the design doc. Legacy
        # realized_slippage_bps is NULL on every new row and would
        # always log as `slip=Nonebps`.
        signed = record.slippage_signed_bps
        kind = record.slippage_benchmark_kind or "unknown"
        quality = record.slippage_measurement_quality or "unknown"
        logger.info(
            f"trade logged: {record.side} {record.qty} {record.symbol} "
            f"@ ${record.avg_fill_price} [{record.strategy}] "
            f"slip_signed={signed}bps kind={kind} quality={quality}"
        )
        return persisted_pnl

    def read_all(self) -> list[dict]:
        """Read all trade records from the database. For reporting, not hot path."""
        if not os.path.exists(self._path):
            return []
        conn = self._ensure_db()
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            f"SELECT {', '.join(TRADE_COLUMNS)} FROM trades ORDER BY id"
        )
        return [dict(row) for row in cursor.fetchall()]

    def read_trades_in_range(
        self, start_date: str, end_date: str
    ) -> list[dict]:
        """Read trades whose timestamp falls within [start_date, end_date] (date prefix match)."""
        if not os.path.exists(self._path):
            return []
        conn = self._ensure_db()
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            f"SELECT {', '.join(TRADE_COLUMNS)} FROM trades "
            "WHERE substr(timestamp, 1, 10) >= ? AND substr(timestamp, 1, 10) <= ? "
            "ORDER BY id",
            (start_date, end_date),
        )
        return [dict(row) for row in cursor.fetchall()]

    def read_recent_execution_quality_slippage(
        self, last_n: int
    ) -> list[float]:
        """Adverse bps for the last N execution-quality MARKET fills.

        Feeds `RiskManager.seed_slippage_samples` at engine startup so
        the drift kill switch survives restarts. Returns oldest-first so
        the caller can append in chronological order.

        Selection mirrors `_record_fill` exactly, and both derive from
        `execution_quality_sql()`:

          - MARKET orders only. Arrival price is not a meaningful
            benchmark for a resting LIMIT fill.
          - execution-quality benchmark family only. A
            `fallback_latest_close` row measures market drift between
            the last bar close and the fill, not fill quality.
          - live quality tiers only, never reconstructed ones.
          - arrival-midpoint contract v2 only. Older rows predate the quote
            freshness/spread guards and cannot be certified after the fact.

        If these selections ever diverge, the kill switch would judge live
        fills against a differently-shaped history;
        `TestSlippageFamilies.test_sql_predicate_matches_python_predicate`
        pins the shared SQL/Python definition and
        `TestExecutionQualitySlippageSeedRead` pins seeding.
        """
        if not os.path.exists(self._path):
            return []
        predicate, predicate_params = execution_quality_sql()
        conn = self._ensure_db()
        cursor = conn.execute(
            "SELECT slippage_adverse_bps FROM trades "
            "WHERE order_type = 'market' "
            "AND status IN ('filled', 'partial') "
            f"AND {predicate} "
            "AND slippage_adverse_bps IS NOT NULL "
            "ORDER BY id DESC LIMIT ?",
            (*predicate_params, last_n),
        )
        out: list[float] = []
        for (adverse,) in cursor.fetchall():
            try:
                value = float(adverse)
            except (TypeError, ValueError):
                continue
            if value < 0:
                # Writer clamps to max(0, signed); a negative here means
                # a corrupt or hand-edited row. Skip rather than raise
                # into startup.
                logger.warning(
                    f"slippage seed: skipping negative adverse value {value}"
                )
                continue
            out.append(value)
        out.reverse()  # chronological
        return out

    def read_recent(self, last_n: int) -> list[dict]:
        """Read the last N trade records."""
        if not os.path.exists(self._path):
            return []
        conn = self._ensure_db()
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            f"SELECT {', '.join(TRADE_COLUMNS)} FROM trades ORDER BY id DESC LIMIT ?",
            (last_n,),
        )
        rows = [dict(row) for row in cursor.fetchall()]
        rows.reverse()  # Return in chronological order
        return rows

    def log_external_close(
        self,
        *,
        symbol: str,
        strategy: str,
        reason: str,
        position_uid: str | None = None,
    ) -> None:
        """
        Write a synthetic sell record when a position disappears externally
        (stop-out, manual liquidation, margin call, etc.) without the bot
        placing the closing order.

        Fill price is None because we don't know the exact execution price.
        The reason field carries the detection context.

        Slippage unification (Phase 1) codepath §12 — these rows have no
        honest fill price let alone a benchmark, so all new slippage
        columns write 'unavailable' and the metric values stay NULL.
        Legacy columns dual-write NULL too (a change from the prior
        0.0 placeholder) — these rows never had real measurements and
        consumers should distinguish 'no fill' from 'zero slippage'.
        """
        record = TradeRecord(
            timestamp=datetime.now(timezone.utc).isoformat(),
            symbol=symbol,
            side="sell",
            qty=0,
            avg_fill_price=None,
            order_id=None,
            strategy=strategy,
            reason=reason,
            stop_price=0.0,
            entry_reference_price=None,
            modeled_slippage_bps=None,
            realized_slippage_bps=None,
            order_type="unknown",
            status="filled",
            requested_qty=0,
            filled_qty=0,
            initial_stop_loss=None,
            initial_risk_per_share=None,
            initial_risk_dollars=None,
            realized_pnl=None,
            r_multiple=None,
            entry_timestamp=None,
            exit_timestamp=datetime.now(timezone.utc).isoformat(),
            position_id=(
                position_uid
                if position_uid and _OCC_OPTION_SYMBOL.fullmatch(symbol)
                else symbol
            ),
            position_type="single_leg",
            position_uid=position_uid,
            slippage_benchmark_price=None,
            slippage_benchmark_kind="unavailable",
            slippage_benchmark_timestamp=None,
            slippage_measurement_quality="unavailable",
            slippage_signed_bps=None,
            slippage_adverse_bps=None,
            stop_trigger_price=None,
        )
        self.log(record)

    def log_spread_fill(
        self,
        *,
        position_id: str,
        strategy: str,
        short_occ: str,
        long_occ: str,
        qty: float,
        net_price: float,
        order_id: str | None = None,
        opening: bool,
        realized_pnl: float | None = None,
        reason: str = "",
        submitted_limit_price: float | None = None,
        realized_slippage_bps: float | None = None,
        initial_risk_dollars: float | None = None,
        is_full_close: bool = True,
    ) -> None:
        """
        Write trade-log rows for a multi-leg (MLEG) credit-spread fill (11.29).

        **One row per leg**, both keyed by the same raw ``position_id`` with
        ``position_type='spread'``. Their ``position_uid`` uses the canonical
        ``pos_<position_id>`` lifecycle identity. Recording both OCC legs lets
        startup reconciliation rebuild the full spread Position after a
        restart — a single short-leg row alone cannot identify the long leg.

        Leg sides reflect the actual trade: opening a bull put credit spread
        sells the short (higher-strike) put and buys the long (lower-strike)
        put; closing reverses both. The net economics (``net_price`` — credit
        received on open, debit paid on close, both positive) go on the
        short-leg row; the long-leg row carries NULL because Alpaca's combo
        result does not expose an individual leg fill price.
        When ``submitted_limit_price`` is provided, the short-leg
        ``entry_reference_price`` stores the absolute submitted combo limit
        used for slippage attribution rather than the actual net fill price.

        ``realized_pnl`` is the closed spread's net P&L
        (``(net_credit − net_debit) × qty × 100``) — provided only on a close.
        It is written to the short-leg row so
        ``read_strategy_realized_pnl_summary`` (which counts spread rows)
        rolls credit-spread P&L into the sleeve HWM / drawdown gate.

        ``initial_risk_dollars`` is the spread's max-loss basis at open
        (``(width − net_credit) × 100 × qty``). The caller computes it from
        the ``SpreadExecutionPlan`` / ``OpenSpread`` in scope. On the open
        path it is written to the short-leg row so the close path can read
        it back. On the close path, it is combined with ``realized_pnl`` to
        produce the R-multiple: ``r_multiple = realized_pnl /
        initial_risk_dollars``. If the caller omits it on the close path
        (e.g. external-close detection without an in-memory ``OpenSpread``),
        the close path falls back to the most recent open row for
        ``position_id``. When neither source yields a finite positive
        basis, ``r_multiple`` stays NULL — the Strategy Health design
        (§5.1, edge.py:149-156) tolerates this and falls back to dollar
        metrics.

        ``position_type='spread'`` rows are deliberately excluded from
        ``read_all_open_owners`` / ``read_owner_for_symbol`` so the engine's
        single-leg ownership restore never mistakes a spread leg for a
        standalone position — see ``read_open_spread_positions`` for the
        spread-aware restore path.
        """
        from engine.positions import spread_substrate_uid

        now_iso = datetime.now(timezone.utc).isoformat()
        position_uid = spread_substrate_uid(position_id)
        default_reason = "spread entry" if opening else "spread exit"
        # Short leg: sold to open / bought to close. Long leg: the reverse.
        short_side = "sell" if opening else "buy"
        long_side = "buy" if opening else "sell"
        submitted_reference = (
            abs(float(submitted_limit_price))
            if submitted_limit_price is not None
            else None
        )
        short_ref_price: float | None = (
            submitted_reference
            if submitted_reference is not None and submitted_reference > 0
            else (float(net_price) if float(net_price) > 0 else None)
        )
        short_slippage_bps = (
            round(float(realized_slippage_bps), 2)
            if realized_slippage_bps is not None
            else mleg_realized_slippage_bps(
                opening=opening,
                submitted_limit_price=submitted_limit_price,
                actual_net_price=net_price,
            )
        )

        # On a close, fall back to the open row's stored basis when the
        # caller didn't supply one (external-close path can lose `released`).
        if not opening and initial_risk_dollars is None:
            initial_risk_dollars = self._read_latest_open_spread_risk_basis(
                position_id=position_id,
            )

        # PR #56 R4: the row's `status` column must reflect whether the
        # event was a partial or full close, so restart restoration via
        # read_strategy_realized_pnl_summary can apply the same
        # is_full_close gate the live allocator applies. Opens are
        # atomic (MLEG combo orders fill or reject as a whole, per
        # Alpaca semantics) and always written as 'filled'. Closes use
        # the engine-supplied flag.
        row_status = "filled" if (opening or is_full_close) else "partial"

        basis = (
            float(initial_risk_dollars)
            if initial_risk_dollars is not None
            and math.isfinite(float(initial_risk_dollars))
            and float(initial_risk_dollars) > 0
            else None
        )
        r_multiple: float | None = None
        if not opening and basis is not None and realized_pnl is not None:
            pnl_f = float(realized_pnl)
            if math.isfinite(pnl_f):
                r_multiple = pnl_f / basis

        # ── Slippage unification (Phase 2) codepath §11 ──
        # The short leg carries the economic measurement against the
        # submitted combo limit; the long leg is structural and writes
        # NULL slippage on the new columns. Legacy `modeled_slippage_bps`
        # / `realized_slippage_bps` are no longer written (Phase 1
        # dual-write removed) — both legs get NULL on the legacy
        # columns. SUM/AVG consumers have migrated to the new columns.
        short_new_kind: SlippageBenchmarkKind
        short_new_quality: SlippageMeasurementQuality
        short_new_benchmark_price: float | None
        short_new_signed_bps: float | None
        short_new_adverse_bps: float | None
        if submitted_limit_price is not None and abs(float(submitted_limit_price)) > 0:
            short_new_kind = "combo_limit"
            short_new_quality = "primary"
            short_new_benchmark_price = abs(float(submitted_limit_price))
            short_new_signed_bps = float(short_slippage_bps)
            short_new_adverse_bps = max(0.0, short_new_signed_bps)
        else:
            short_new_kind = "unavailable"
            short_new_quality = "unavailable"
            short_new_benchmark_price = None
            short_new_signed_bps = None
            short_new_adverse_bps = None

        def _leg_record(
            symbol: str,
            side: str,
            price: float | None,
            pnl: float | None,
            *,
            entry_reference_price: float | None,
            risk_dollars: float | None,
            r_mult: float | None,
            new_benchmark_kind: SlippageBenchmarkKind,
            new_measurement_quality: SlippageMeasurementQuality,
            new_benchmark_price: float | None,
            new_signed_bps: float | None,
            new_adverse_bps: float | None,
        ) -> TradeRecord:
            return TradeRecord(
                timestamp=now_iso,
                symbol=symbol,
                side=side,
                qty=qty,
                avg_fill_price=price,
                order_id=order_id,
                strategy=strategy,
                reason=reason or default_reason,
                stop_price=0.0,
                entry_reference_price=entry_reference_price,
                modeled_slippage_bps=None,
                realized_slippage_bps=None,
                order_type="mleg",
                status=row_status,
                requested_qty=qty,
                filled_qty=qty,
                initial_stop_loss=None,
                initial_risk_per_share=None,
                initial_risk_dollars=risk_dollars,
                realized_pnl=pnl,
                r_multiple=r_mult,
                entry_timestamp=now_iso if opening else None,
                exit_timestamp=None if opening else now_iso,
                position_id=position_id,
                position_type="spread",
                # Keep the raw UUID for spread reconstruction; position_uid
                # must match the parent lifecycle row exactly.
                position_uid=position_uid,
                slippage_benchmark_price=new_benchmark_price,
                slippage_benchmark_kind=new_benchmark_kind,
                slippage_benchmark_timestamp=now_iso if new_benchmark_price is not None else None,
                slippage_measurement_quality=new_measurement_quality,
                slippage_signed_bps=(
                    round(new_signed_bps, 2) if new_signed_bps is not None else None
                ),
                slippage_adverse_bps=(
                    round(new_adverse_bps, 2) if new_adverse_bps is not None else None
                ),
            )

        # realized_pnl, initial_risk_dollars, and r_multiple ride the short-leg
        # row alongside the net economics; the long-leg row has no individual
        # fill or reference price in Alpaca's combo result, so both are NULL.
        # Insert both legs in one transaction.  The pair is the durable MLEG
        # accounting receipt used to deduplicate worker/stream/REST replays.
        short_record = _leg_record(
            short_occ,
            short_side,
            float(net_price) if float(net_price) > 0 else None,
            realized_pnl,
            entry_reference_price=short_ref_price,
            risk_dollars=basis,
            r_mult=r_multiple,
            new_benchmark_kind=short_new_kind,
            new_measurement_quality=short_new_quality,
            new_benchmark_price=short_new_benchmark_price,
            new_signed_bps=short_new_signed_bps,
            new_adverse_bps=short_new_adverse_bps,
        )
        # Long leg is structural — new columns write NULL/'unavailable'.
        # Legacy columns also NULL (Phase 1 dual-write removed).
        long_record = _leg_record(
            long_occ,
            long_side,
            None,
            None,
            entry_reference_price=None,
            risk_dollars=None,
            r_mult=None,
            new_benchmark_kind="unavailable",
            new_measurement_quality="unavailable",
            new_benchmark_price=None,
            new_signed_bps=None,
            new_adverse_bps=None,
        )
        conn = self._ensure_db()
        records = (short_record, long_record)
        columns = ", ".join(TRADE_COLUMNS)
        placeholders = ", ".join(["?"] * len(TRADE_COLUMNS))
        try:
            conn.executemany(
                f"INSERT INTO trades ({columns}) VALUES ({placeholders})",
                [list(record.as_dict().values()) for record in records],
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        logger.info(
            f"spread {'entry' if opening else 'exit'} logged: {short_occ}/{long_occ} "
            f"qty={qty} net=${net_price:.2f}/sh [{strategy}] position_id={position_id[:8]}"
        )

    def read_spread_entry_context(self, *, position_id: str) -> dict | None:
        """Return the persisted opening economics for one spread lifecycle.

        This intentionally ignores whether broker legs are still open.  Close
        reconciliation may run after both legs disappeared, when runtime
        ownership cannot be reconstructed but the original entry rows remain
        authoritative for symbols, quantity, credit, and strategy attribution.
        """
        if not os.path.exists(self._path):
            return None
        try:
            conn = self._ensure_db()
        except sqlite3.Error:
            return None
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT strategy, symbol, side, qty, avg_fill_price, "
            "exit_timestamp, status "
            "FROM trades WHERE position_type = 'spread' "
            "AND position_id = ? AND status IN ('filled', 'partial') "
            "ORDER BY id",
            (position_id,),
        ).fetchall()
        opening_rows = [row for row in rows if row["exit_timestamp"] is None]
        short_row = next(
            (row for row in opening_rows if row["side"] == "sell"), None
        )
        long_row = next(
            (row for row in opening_rows if row["side"] == "buy"), None
        )
        if short_row is None or long_row is None:
            return None
        net_credit = float(short_row["avg_fill_price"] or 0.0)
        opened_qty = float(short_row["qty"] or 0.0)
        partial_close_qty = sum(
            float(row["qty"] or 0.0)
            for row in rows
            if row["exit_timestamp"] is not None
            and row["status"] == "partial"
            and row["side"] == "buy"
        )
        qty = opened_qty - partial_close_qty
        if net_credit <= 0.0 or qty <= 0.0:
            return None
        return {
            "strategy": short_row["strategy"],
            "short_occ": short_row["symbol"],
            "long_occ": long_row["symbol"],
            "qty": qty,
            "net_credit": net_credit,
        }

    def _read_latest_open_spread_risk_basis(
        self, *, position_id: str
    ) -> float | None:
        """Return the most recent open spread row's initial_risk_dollars
        for ``position_id``, or None if no usable basis exists.

        Used by the close path in ``log_spread_fill`` when the caller did
        not pass an explicit basis (external-close detection has no
        in-memory ``OpenSpread``). Matches the spread leg open by
        ``position_type='spread'``, ``side='sell'`` (the short leg, which
        carries the basis), ``realized_pnl IS NULL`` (open rows, not prior
        closes), and ``initial_risk_dollars IS NOT NULL``.
        """
        if not os.path.exists(self._path):
            return None
        try:
            conn = self._ensure_db()
        except sqlite3.Error:
            return None
        cursor = conn.execute(
            "SELECT initial_risk_dollars FROM trades "
            "WHERE position_id = ? "
            "AND position_type = 'spread' "
            "AND side = 'sell' "
            "AND realized_pnl IS NULL "
            "AND initial_risk_dollars IS NOT NULL "
            "ORDER BY id DESC LIMIT 1",
            (position_id,),
        )
        row = cursor.fetchone()
        if row is None:
            return None
        try:
            value = float(row[0])
        except (TypeError, ValueError):
            return None
        return value if math.isfinite(value) and value > 0 else None

    def log_stop_fill(
        self,
        *,
        symbol: str,
        strategy: str,
        qty: float,
        avg_fill_price: float,
        stop_price: float | None = None,
        measurement_quality: SlippageMeasurementQuality = "primary",
        order_id: str | None = None,
        timestamp_override: datetime | None = None,
        position_uid: str | None = None,
    ) -> float | None:
        """
        Write a confirmed stop-fill record when the WebSocket stream delivers
        an exact bracket stop execution (price and qty known).

        Return the committed per-order realized P&L, or None if the
        entry basis is unavailable.

        Distinct from log_external_close, which is the fallback for positions
        that disappear without a confirmed fill event.

        `stop_price` is the stop trigger known for the filled order:
        ``update.order.stop_price`` on the legacy WebSocket path,
        ``ClosedOrderInfo.stop_price`` on the recovery path, or the
        substrate order row's intended stop price when the lifecycle
        substrate dispatches a protective_stop / replacement_stop fill.
        It is the authoritative slippage benchmark for stop fills — see
        docs/slippage_unification_design.md §Stop Lifecycle. When None or
        non-positive, the new slippage columns are written as
        ``unavailable`` and signed/adverse values stay NULL.

        Phase 2: legacy `modeled_slippage_bps` / `realized_slippage_bps`
        are no longer written; the new taxonomy columns are the sole
        source of truth.

        `measurement_quality` lets the recovery path tag rows as
        ``recovered`` rather than ``primary``. Forced to ``unavailable``
        when no broker stop_price is provided.

        `timestamp_override` is used by recovery/reconciliation paths that
        discover a missed stop fill later from broker history. When broker
        truth includes the original execution time, prefer that timestamp
        over the later time we noticed and reconstructed the event.
        """
        context = self._read_latest_open_entry_context(
            symbol=symbol,
            strategy=strategy,
        )
        timestamp_dt = timestamp_override or datetime.now(timezone.utc)
        now_iso = timestamp_dt.astimezone(timezone.utc).isoformat()
        initial_stop_loss = None
        initial_risk_per_share = None
        initial_risk_dollars = None
        realized_pnl = None
        r_multiple = None
        entry_timestamp = None
        entry_reference_price: float | None = None
        multiplier = _contract_multiplier(symbol)
        if context is not None:
            initial_stop_loss = context["initial_stop_loss"]
            initial_risk_per_share = context["initial_risk_per_share"]
            entry_timestamp = context["entry_timestamp"]
            raw_reference = context["entry_reference_price"]
            if raw_reference is not None and float(raw_reference) > 0:
                entry_reference_price = float(raw_reference)
        if initial_risk_per_share is None or entry_timestamp is None:
            # Ordering-independent fallback. The substrate persists this
            # stop's sell row before dispatching here, so the open-state
            # replay above nets to zero and reports the position flat
            # even though its entry row is present. Resolve the entry by
            # position_uid instead — see `read_entry_context_by_uid`.
            # Each field is taken on its own merits: a position with no
            # risk basis still has a recoverable entry timestamp.
            recovered = self.read_entry_context_by_uid(
                position_uid, exclude_order_id=order_id,
            )
            if recovered is not None:
                got = []
                if initial_risk_per_share is None and (
                    recovered["initial_risk_per_share"] is not None
                ):
                    initial_stop_loss = recovered["initial_stop_loss"]
                    initial_risk_per_share = recovered["initial_risk_per_share"]
                    got.append("risk basis")
                if entry_timestamp is None and recovered["entry_timestamp"]:
                    entry_timestamp = recovered["entry_timestamp"]
                    got.append("entry timestamp")
                if entry_reference_price is None:
                    recovered_reference = recovered["entry_reference_price"]
                    if (
                        recovered_reference is not None
                        and float(recovered_reference) > 0
                    ):
                        entry_reference_price = float(recovered_reference)
                if got:
                    logger.info(
                        f"{symbol} [{strategy}] log_stop_fill: "
                        f"{' + '.join(got)} recovered by "
                        f"position_uid={position_uid} (open-state replay "
                        f"saw the position as flat)"
                    )
        if initial_risk_per_share is not None:
            initial_risk_dollars = float(initial_risk_per_share) * qty * multiplier
        entry_basis = self._resolve_entry_fill_basis(
            symbol=symbol,
            strategy=strategy,
            context=context,
            position_uid=position_uid,
            caller="log_stop_fill",
        )
        if entry_basis is not None:
            realized_pnl = (avg_fill_price - entry_basis) * qty * multiplier
            if initial_risk_dollars and initial_risk_dollars > 0:
                r_multiple = realized_pnl / initial_risk_dollars

        # ── Slippage unification (Phase 1) ──
        # Broker stop_price is the authoritative benchmark. When absent,
        # non-finite, or non-numeric (Defect 4 defense-in-depth — engine
        # callers already filter via _finite_or_none, but this guard
        # also catches any future caller that passes a raw broker
        # payload such as a string), the new columns honestly report
        # `unavailable`; legacy columns retain their pre-unification
        # fallback for Phase 1 compat.
        coerced_stop: float | None = None
        if stop_price is not None:
            try:
                coerced_stop = float(stop_price)
            except (TypeError, ValueError):
                coerced_stop = None
        broker_stop_available = (
            coerced_stop is not None
            and math.isfinite(coerced_stop)
            and coerced_stop > 0
        )
        new_slippage_benchmark_price: float | None = None
        new_slippage_benchmark_kind: SlippageBenchmarkKind = "unavailable"
        new_slippage_benchmark_timestamp: str | None = None
        new_slippage_quality: SlippageMeasurementQuality = "unavailable"
        new_slippage_signed_bps: float | None = None
        new_slippage_adverse_bps: float | None = None
        new_stop_trigger_price: float | None = None

        if broker_stop_available:
            # Use the already-coerced value rather than re-coercing
            # raw stop_price (which could be a string and raise).
            benchmark = coerced_stop
            signed = single_leg_realized_slippage_bps(
                side="sell",
                reference_price=benchmark,
                actual_fill_price=avg_fill_price,
            )
            new_slippage_benchmark_price = benchmark
            new_slippage_benchmark_kind = "active_stop_price"
            new_slippage_benchmark_timestamp = now_iso
            new_slippage_quality = measurement_quality
            new_slippage_signed_bps = signed
            new_slippage_adverse_bps = max(0.0, signed)
            new_stop_trigger_price = benchmark

        # Phase 2: legacy dual-write removed. The new taxonomy
        # columns are the sole source of truth.
        record = TradeRecord(
            timestamp=now_iso,
            symbol=symbol,
            side="sell",
            qty=qty,
            avg_fill_price=avg_fill_price,
            order_id=order_id,
            strategy=strategy,
            reason="stop_triggered",
            stop_price=avg_fill_price,
            entry_reference_price=entry_reference_price,
            modeled_slippage_bps=None,
            realized_slippage_bps=None,
            order_type="stop",
            status="filled",
            requested_qty=qty,
            filled_qty=qty,
            initial_stop_loss=initial_stop_loss,
            initial_risk_per_share=initial_risk_per_share,
            initial_risk_dollars=initial_risk_dollars,
            realized_pnl=realized_pnl,
            r_multiple=r_multiple,
            entry_timestamp=entry_timestamp,
            exit_timestamp=now_iso,
            position_id=(
                position_uid
                if position_uid and _OCC_OPTION_SYMBOL.fullmatch(symbol)
                else symbol
            ),
            position_type="single_leg",
            # PR #56 R1: persist position_uid so restart reconstruction
            # of the allocator's trade-count dedup state matches live
            # behavior.
            position_uid=position_uid,
            slippage_benchmark_price=new_slippage_benchmark_price,
            slippage_benchmark_kind=new_slippage_benchmark_kind,
            slippage_benchmark_timestamp=new_slippage_benchmark_timestamp,
            slippage_measurement_quality=new_slippage_quality,
            slippage_signed_bps=(
                round(new_slippage_signed_bps, 2)
                if new_slippage_signed_bps is not None
                else None
            ),
            slippage_adverse_bps=(
                round(new_slippage_adverse_bps, 2)
                if new_slippage_adverse_bps is not None
                else None
            ),
            stop_trigger_price=new_stop_trigger_price,
        )
        return self.log(record)

    def read_owner_for_symbol(self, symbol: str) -> str | None:
        """
        Return the strategy_name that owns the currently-open position for
        `symbol` per the trade log, or None if the position is closed (or
        never traded).
        """
        state = self._read_single_leg_open_state().get(symbol)
        if state is None or state["open_qty"] <= 0:
            return None
        return state["strategy"]

    def read_all_open_owners(self) -> dict[str, str]:
        """
        Return ``{symbol: strategy_name}`` for every still-open single-leg
        position reconstructed from the append-only trade log.

        This is the trade log's view of currently-open positions and their
        owning strategies, including positions that have been partially
        reduced by one or more sell rows. Startup uses this as a legacy
        ownership fallback only when no lifecycle claim exists. Spread
        reconstruction and accounting consumers still use trade history.
        """
        return {
            symbol: state["strategy"]
            for symbol, state in self._read_single_leg_open_state().items()
            if state["open_qty"] > 0 and state["strategy"]
        }

    def read_open_risk_by_strategy(self) -> dict[str, float]:
        """Open initial-R per strategy, in dollars — the heat ledger.

        PLAN 11.60. See `read_open_risk_by_strategy_with_gaps`.
        """
        totals, _ = self.read_open_risk_by_strategy_with_gaps()
        return totals

    def read_open_risk_by_strategy_with_gaps(
        self,
    ) -> tuple[dict[str, float], dict[str, list[str]]]:
        """Open initial-R per strategy, plus the symbols that could not be priced.

        Returns ``(totals_by_strategy, unpriced_symbols_by_strategy)``.

        Risk is fixed when the bet is sized and does not change afterwards, so
        this reads the value the position was admitted with rather than
        re-deriving it from a current stop::

            initial_risk_dollars x (open_qty / entry filled_qty)

        **Why `initial_risk_dollars` and not `initial_risk_per_share x
        open_qty`.** They disagree on multi-tranche fills. `initial_risk_dollars`
        is LATEST-NON-NULL in the upsert and deliberately *follows the fills* —
        each fill event rewrites it, and the completing fill or the cancellation
        stands last (PR #105 review). `initial_risk_per_share` is
        PRESERVE-FIRST-NON-NULL, so it freezes at the first tranche's price. An
        entry that fills 40 shares at one price and 60 at another would keep the
        first tranche's per-share risk and multiply it by the final quantity,
        mis-stating the position's true initial risk in whichever direction the
        second tranche moved.

        The ratio pro-rates a partially exited position: `open_qty` comes from
        the chronological replay (reduced by every sell), while the denominator
        is the entry order's cumulative filled quantity.

        A symbol lands in the gaps map when it is open but has no recorded
        `initial_risk_dollars` — risk that was never bounded, which is not the
        same as zero. Callers must not read its absence from the totals as no
        risk; see `TradingEngine._heat_cap_allows`.
        """
        totals: dict[str, float] = {}
        gaps: dict[str, list[str]] = {}

        # Open the connection FIRST, and let sqlite3.Error propagate.
        #
        # This reader must NOT do what its neighbours do. The shared replay
        # helper swallows a failed `_ensure_db()` and returns `{}`, which is
        # indistinguishable from "no open positions" — fine for ownership
        # restoration, unacceptable here: a caller enforcing a risk cap would
        # read an unavailable database as zero open heat and admit the entry.
        # Unknown risk must not become zero risk, so the failure has to reach
        # the caller. `TradingEngine._heat_cap_allows` refuses on it when
        # enforcement is on.
        #
        # A database that does not exist yet is a different case and stays
        # zero: no trades have been logged, so there is genuinely no heat.
        conn = self._ensure_db()
        conn.row_factory = sqlite3.Row

        state = self._read_single_leg_open_state()
        if not state:
            return totals, gaps

        for symbol, position in state.items():
            open_qty = float(position.get("open_qty") or 0.0)
            strategy = position.get("strategy")
            if not strategy or open_qty <= 0:
                continue
            # Latest buy row for the symbol is this position's entry: the
            # duplicate-position guard forbids pyramiding, and partial fills
            # upsert onto the same order_id rather than appending.
            row = conn.execute(
                "SELECT initial_risk_dollars, filled_qty FROM trades "
                "WHERE symbol = ? AND strategy = ? AND side = 'buy' "
                "ORDER BY id DESC LIMIT 1",
                (symbol, strategy),
            ).fetchone()
            risk = None if row is None else row["initial_risk_dollars"]
            entry_qty = 0.0 if row is None else float(row["filled_qty"] or 0.0)
            if risk is None or entry_qty <= 0:
                gaps.setdefault(strategy, []).append(symbol)
                continue
            ratio = min(1.0, open_qty / entry_qty)
            totals[strategy] = totals.get(strategy, 0.0) + float(risk) * ratio
        return totals, gaps

    def read_open_spread_positions(self) -> list[dict]:
        """
        Reconstruct currently-open multi-leg credit spreads from the trade log.

        Returns one dict per open spread::

            {
              "position_id": str,
              "strategy": str,
              "leg_symbols": [occ, occ],   # both legs, append order
              "net_credit": float,         # $/share collected at open
              "qty": float,
            }

        A spread is *fully closed* when its ``position_id`` has a close
        row with ``status='filled'`` (a full-close MLEG event). Rows with
        ``status='partial'`` represent partial closes that leave a
        residual still open at the broker — they reduce the reconstructed
        ``qty`` but do NOT mark the position as closed (PR #56 R5 fix).
        Previously, any row carrying an ``exit_timestamp`` marked the
        position closed, silently dropping spreads that had been only
        partially closed before restart.

        ``net_credit`` is taken from the open row whose ``avg_fill_price``
        is non-zero — ``log_spread_fill`` puts the combo net on the
        short-leg row and 0.0 on the long-leg row.

        Used by the engine on startup to rebuild spread ``Position``
        records instead of mis-assigning the legs as single-leg positions.
        """
        if not os.path.exists(self._path):
            return []
        try:
            conn = self._ensure_db()
        except sqlite3.Error:
            return []
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            "SELECT position_id, strategy, symbol, side, avg_fill_price, "
            "       qty, entry_timestamp, exit_timestamp, status, id "
            "FROM trades "
            "WHERE position_type = 'spread' "
            "AND status IN ('filled', 'partial') "
            "ORDER BY id"
        )
        grouped: dict[str, dict] = {}
        for row in cursor.fetchall():
            pid = row["position_id"]
            if pid is None:
                continue
            entry = grouped.setdefault(
                pid,
                {
                    "position_id": pid,
                    "strategy": row["strategy"],
                    "leg_symbols": [],
                    "net_credit": 0.0,
                    "qty": float(row["qty"] or 0.0),
                    "_closed": False,
                    # Track the cumulative partial-close qty per position
                    # so we can report a residual qty on partial-only
                    # spreads. Only the short-leg close row's qty counts
                    # (the long-leg row mirrors it for spreads).
                    "_partial_close_qty": 0.0,
                    # `_open_qty` tracks what was opened (from open rows)
                    # so we can compute open_qty - partial_close_qty for
                    # the residual.
                    "_open_qty": 0.0,
                },
            )
            row_status = row["status"]
            row_exit = row["exit_timestamp"]
            if row_exit is not None:
                # Close-side row. Only a status='filled' close marks the
                # position fully closed. status='partial' rows accumulate
                # qty toward the residual computation but leave the
                # position open.
                if row_status == "filled":
                    entry["_closed"] = True
                elif row["side"] == "buy":
                    # Spread close: short leg is bought back; long leg
                    # is sold. Only count one leg's qty to avoid
                    # double-counting.
                    entry["_partial_close_qty"] += float(row["qty"] or 0.0)
                continue
            # Open-side leg row.
            sym = row["symbol"]
            if sym not in entry["leg_symbols"]:
                entry["leg_symbols"].append(sym)
            price = float(row["avg_fill_price"] or 0.0)
            # On open, the short leg carries the net credit and the
            # canonical qty. Capture both there.
            if price > 0.0:
                entry["net_credit"] = price
                entry["qty"] = float(row["qty"] or entry["qty"])
                entry["_open_qty"] = float(row["qty"] or entry["_open_qty"])

        # Apply residual qty before returning. If a spread has had a
        # partial close but no full close, the reconstructed qty is
        # open_qty - cumulative_partial_close_qty.
        results: list[dict] = []
        for entry in grouped.values():
            if entry["_closed"]:
                continue
            if len(entry["leg_symbols"]) != 2:
                continue
            residual_qty = entry["_open_qty"] - entry["_partial_close_qty"]
            if residual_qty <= 0:
                # All open qty has been partially closed but no
                # status='filled' row was written. Treat as effectively
                # closed (defensive — should be rare).
                continue
            entry["qty"] = residual_qty
            results.append({
                k: v for k, v in entry.items()
                if not k.startswith("_")
            })
        return results

    def read_realized_pnl_events_for_day(
        self, day: str,
    ) -> list[tuple[str, float]]:
        """Return ``(strategy, realized_pnl)`` for every realized-P&L row
        whose ``exit_timestamp`` falls on the given UTC date.

        Used by the EOD summary path so the daily report reflects the
        trade log (the source of truth) instead of an in-memory
        accumulator that resets on every bot recycle and was never
        populated in production (no caller of ``record_trade_pnl``).

        ``day`` is the UTC date in ``YYYY-MM-DD`` format. A single-day
        window of ``read_realized_pnl_events_in_range``; see there for
        which rows qualify.
        """
        if not day:
            return []
        return self.read_realized_pnl_events_in_range(day, day)

    def read_realized_pnl_components_for_day(
        self, day: str,
    ) -> list[tuple[str, float, str]]:
        """Return realized components with a stable lifecycle identity.

        A single position can produce multiple honest realized rows, such as
        a whole-share protective-stop fill followed by fractional-residual
        cleanup. Reports must sum every component while counting that position
        once. Legacy rows without ``position_uid`` receive a row-local key so
        unrelated historical closes are never collapsed together.
        """
        if not day:
            return []
        return self.read_realized_pnl_components_in_range(day, day)

    def read_realized_pnl_components_in_range(
        self, start: str, end: str,
    ) -> list[tuple[str, float, str]]:
        """Return ``(strategy, realized_pnl, lifecycle_key)`` components."""
        if not start or not end or not os.path.exists(self._path):
            return []
        try:
            conn = self._ensure_db()
        except sqlite3.Error:
            return []
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            "SELECT id, strategy, realized_pnl, position_uid FROM trades "
            "WHERE (side = 'sell' OR position_type = 'spread') "
            "AND status IN ('filled', 'partial') "
            "AND realized_pnl IS NOT NULL "
            "AND substr(exit_timestamp, 1, 10) BETWEEN ? AND ? "
            "ORDER BY id ASC",
            (start, end),
        )
        return [
            (
                row["strategy"],
                float(row["realized_pnl"]),
                str(row["position_uid"] or f"legacy-row-{row['id']}"),
            )
            for row in cursor.fetchall()
        ]

    def read_realized_pnl_events_in_range(
        self, start: str, end: str,
    ) -> list[tuple[str, float]]:
        """Return ``(strategy, realized_pnl)`` for every realized-P&L row
        whose ``exit_timestamp`` falls in ``[start, end]`` inclusive.

        ``start`` and ``end`` are UTC dates in ``YYYY-MM-DD`` format.
        Each row with a non-null ``realized_pnl`` that closed in the
        window — single-leg sell-side close rows AND credit-spread close
        rows — contributes exactly one tuple. Partial-close rows
        (``status='partial'``) are included: their dollar contribution is
        real and belongs in the total, the same way the live allocator's
        running P&L counts them.

        The daily and weekly reports both read realized P&L through this
        one query rather than each writing their own. Two hand-rolled
        variants of "which rows count as a realized close" would drift,
        and the weekly report is exactly where a quiet disagreement with
        the daily numbers would go unnoticed.
        """
        if not start or not end or not os.path.exists(self._path):
            return []
        try:
            conn = self._ensure_db()
        except sqlite3.Error:
            return []
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            "SELECT strategy, realized_pnl FROM trades "
            "WHERE (side = 'sell' OR position_type = 'spread') "
            "AND status IN ('filled', 'partial') "
            "AND realized_pnl IS NOT NULL "
            "AND substr(exit_timestamp, 1, 10) BETWEEN ? AND ? "
            "ORDER BY id ASC",
            (start, end),
        )
        return [
            (row["strategy"], float(row["realized_pnl"]))
            for row in cursor.fetchall()
        ]

    def read_strategy_realized_pnl_summary(
        self,
        strategies: list[str] | set[str] | tuple[str, ...] | None = None,
    ) -> dict[str, dict]:
        """
        Reconstruct per-strategy cumulative realized P&L, HWM, completed
        round-trip count, and the set of seen position_uids from the trade
        log.

        Contributing rows: single-leg sell-side closes, plus credit-spread
        rows (``position_type='spread'``) — both with a non-null
        ``realized_pnl`` and status in {filled, partial}. The HWM is the
        running maximum of cumulative realized P&L in append order.

        **trade_count counts completed round trips, not contributing rows.**
        A row's contribution to trade_count is gated by ``status='filled'``
        — partial-close rows update P&L and HWM (dollar math is honest)
        but do NOT increment the completed-trades counter. This matches
        the live allocator's ``is_full_close=True`` gating, so a bot
        restart in the middle of a partial-close-then-residual sequence
        sees the same trade_count the live engine would have seen at
        that moment (PR #56 R3).

        Two ``status='filled'`` events for the same position_uid count
        once. Rows without a position_uid (legacy data) each count as
        one trade — there's no identifier to deduplicate against.
        ``seen_position_uids`` is the deduplication set returned as a
        sorted list so the allocator can restore the same dedup state
        on restart. ``stop_order_ids``, when present, identifies the
        protective stop orders already included in the reconstructed P&L.
        """
        from engine.positions import spread_substrate_uid

        include = set(strategies or [])
        summary: dict[str, dict] = {
            strategy: {
                "realized_pnl": 0.0,
                "hwm": 0.0,
                "trade_count": 0.0,
                "seen_position_uids": set(),
            }
            for strategy in include
        }
        if not os.path.exists(self._path):
            # Convert sets to sorted lists for stable return values.
            for s in summary.values():
                s["seen_position_uids"] = sorted(s["seen_position_uids"])
            return summary
        try:
            conn = self._ensure_db()
        except sqlite3.Error:
            for s in summary.values():
                s["seen_position_uids"] = sorted(s["seen_position_uids"])
            return summary
        conn.row_factory = sqlite3.Row
        # Single-leg closes are sell-side; credit-spread closes write
        # realized_pnl on the short-leg row, which is side='buy' (bought to
        # close) — so also accept position_type='spread' rows. The
        # `realized_pnl IS NOT NULL` filter prevents double-counting: spread
        # opens and the long-leg close row all carry NULL realized_pnl.
        # status='partial' rows ARE included so their P&L contributes,
        # but they do NOT increment trade_count (that gate lives in
        # the loop body below).
        cursor = conn.execute(
            "SELECT strategy, realized_pnl, position_uid, position_type, status, "
            "order_id, reason "
            "FROM trades "
            "WHERE (side = 'sell' OR position_type = 'spread') "
            "AND status IN ('filled', 'partial') "
            "AND realized_pnl IS NOT NULL "
            "ORDER BY id ASC"
        )
        for row in cursor.fetchall():
            strategy = row["strategy"]
            if include and strategy not in include:
                continue
            if strategy not in summary:
                summary[strategy] = {
                    "realized_pnl": 0.0,
                    "hwm": 0.0,
                    "trade_count": 0.0,
                    "seen_position_uids": set(),
                }
            # Realized P&L and HWM include ALL fill events (filled +
            # partial). The dollar math is honest about every contribution.
            running = summary[strategy]["realized_pnl"] + float(row["realized_pnl"])
            summary[strategy]["realized_pnl"] = running
            if running > summary[strategy]["hwm"]:
                summary[strategy]["hwm"] = running
            if row["reason"] == "stop_triggered" and row["order_id"]:
                summary[strategy].setdefault("stop_order_ids", []).append(
                    row["order_id"]
                )

            # trade_count and seen_position_uids only update on FULL
            # closes. Partial-close rows update P&L (above) but do NOT
            # mark a position as completed — matching the live
            # allocator's is_full_close=True gating (PR #56 R3).
            if row["status"] != "filled":
                continue
            position_uid = row["position_uid"] if "position_uid" in row.keys() else None
            if position_uid and row["position_type"] == "spread":
                # Legacy spread rows stored the raw UUID here. Normalize them
                # at replay so allocator dedup state matches canonical rows.
                position_uid = spread_substrate_uid(position_uid)
            if position_uid:
                if position_uid not in summary[strategy]["seen_position_uids"]:
                    summary[strategy]["seen_position_uids"].add(position_uid)
                    summary[strategy]["trade_count"] += 1
            else:
                # Legacy path — no identifier to dedup against; each
                # filled row counts.
                summary[strategy]["trade_count"] += 1
        # Convert sets to sorted lists for stable return values (callers
        # convert back to sets if needed).
        for s in summary.values():
            s["seen_position_uids"] = sorted(s["seen_position_uids"])
        return summary

    def rebase_entry_stop(
        self,
        *,
        order_id: str,
        new_stop_price: float,
    ) -> bool:
        """Point an entry row's recorded risk basis at a re-placed stop.

        The Donchian post-fill rebuild moves the protective stop to
        ``fill − k×ATR`` (PLAN 11.54). Without this, the trade row keeps
        describing the bracket child that was cancelled, and two things
        go wrong:

        1. ``initial_risk_per_share`` — and therefore every ``r_multiple``
           derived from it — is measured against a stop that no longer
           exists, understating R by however far the stop moved.
        2. ``_repair_missing_protective_stops`` restores from
           ``read_latest_open_stop_price``, so if the GTC stop ever
           disappears (90-day expiry, manual cancel, rejected submission)
           the repair silently re-places at the *old* level and undoes
           the re-anchor.

        Keyed on ``order_id`` — the entry order — because that is unique
        per single-leg row (``uniq_trades_order_id_single_leg``) and is
        the only identifier available at the rebuild site that cannot
        collide with a later round trip on the same symbol.

        Risk-per-share is recomputed as ``|fill − new_stop|`` from the
        row's own ``avg_fill_price``, matching how ``build_record``
        derives it, so the two cannot disagree. Rows with no usable fill
        price are left alone rather than guessed at.

        Returns True when a row was updated. False means no matching
        entry row — expected on paths that never wrote one — and is not
        an error.
        """
        if not order_id or new_stop_price <= 0:
            return False
        conn = self._ensure_db()
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT symbol, avg_fill_price, filled_qty, requested_qty "
            "FROM trades WHERE order_id = ? AND position_type = 'single_leg'",
            (order_id,),
        ).fetchone()
        if row is None:
            return False
        fill = row["avg_fill_price"]
        if fill is None or float(fill) <= 0:
            logger.debug(
                f"rebase_entry_stop: order {order_id} has no usable fill "
                "price — leaving the recorded risk basis alone"
            )
            return False
        risk_per_share = abs(float(fill) - float(new_stop_price))
        # Quantity basis is the ACTUAL filled amount. This runs on fill
        # CONFIRMATION, not COMPLETION, so it can see a partial — that is
        # fine and deliberate: `initial_risk_dollars` is LATEST-NON-NULL in
        # the upsert, so the next fill event rewrites it and the final write
        # stands. Guessing the eventual size from `requested_qty` instead
        # would overstate risk whenever the remainder is cancelled (PR #105
        # review).
        qty = risk_basis_qty(row["filled_qty"])
        risk_dollars = risk_per_share * qty * _contract_multiplier(row["symbol"])
        conn.execute(
            "UPDATE trades SET stop_price = ?, initial_stop_loss = ?, "
            "initial_risk_per_share = ?, initial_risk_dollars = ? "
            "WHERE order_id = ? AND position_type = 'single_leg'",
            (
                float(new_stop_price), float(new_stop_price),
                risk_per_share, risk_dollars, order_id,
            ),
        )
        conn.commit()
        return True

    def read_latest_open_stop_price(
        self, *, symbol: str, strategy: str
    ) -> float | None:
        """
        Return the original fixed stop price for the latest still-open trade
        on `symbol` owned by `strategy`.
        """
        state = self._read_single_leg_open_state().get(symbol)
        if state is None or state["open_qty"] <= 0 or state["strategy"] != strategy:
            return None
        stop_price = float(state.get("stop_price") or 0.0)
        return stop_price if stop_price > 0 else None

    def _read_latest_open_entry_context(
        self, *, symbol: str, strategy: str
    ) -> dict | None:
        """Return decision context and actual fill basis for an open position."""
        state = self._read_single_leg_open_state().get(symbol)
        if state is None or state["open_qty"] <= 0 or state["strategy"] != strategy:
            return None
        return {
            "entry_reference_price": state.get("entry_reference_price"),
            "entry_fill_price": state.get("entry_fill_price"),
            "entry_fill_price_source": state.get("entry_fill_price_source"),
            "initial_stop_loss": state.get("initial_stop_loss"),
            "initial_risk_per_share": state.get("initial_risk_per_share"),
            "entry_timestamp": state.get("entry_timestamp"),
            "open_qty": state.get("open_qty"),
        }

    def read_entry_context_by_uid(
        self,
        position_uid: str | None,
        *,
        exclude_order_id: str | None = None,
    ) -> dict | None:
        """Return the entry row's context for a position, keyed by uid.

        `_read_latest_open_entry_context` answers "what is open right
        now?" by netting buys against sells across the whole trade log.
        That question has a read-after-write hazard on any writer that
        runs *after* its own closing row has been persisted: the replay
        nets to zero, reports the position flat, and returns None — so
        the risk fields silently stay NULL even though the entry row is
        sitting right there.

        That is exactly what the order-lifecycle substrate does for stop
        fills. `apply_order_event` UPSERTs the sell row, and only then
        does `_maybe_dispatch_substrate_stop_fill` call `log_stop_fill`.
        Since PR #76 made the substrate the primary stop-fill handler
        this is the normal path, not an edge case — ANET (2026-07-17)
        and AAPL (2026-07-31) both booked real losses with a NULL
        `r_multiple` and an `entry_timestamp` stamped at exit time.

        This lookup asks the ordering-independent question instead:
        "what was the entry for *this* position?" It resolves a specific
        record by key rather than counting anything, so it cannot be
        perturbed by whether the closing row exists yet. Same shape as
        `read_lifecycle_entry_basis`, which already solved this for the
        P&L basis.

        The risk basis and the entry timestamp are recovered
        **independently**. An earlier version gated the whole lookup on
        `initial_risk_per_share IS NOT NULL`, which meant a position
        whose entry carries no risk basis (entries predating risk-field
        recording legitimately have none) lost its entry timestamp too —
        a coupling with no reason to exist. Each field is returned on
        its own merits; callers take whichever they are missing.

        `exclude_order_id` skips the row currently being written. By the
        time the accounting writer runs, the substrate has already
        inserted that row, and without this guard a position whose entry
        was never logged to `trades` would read its own closing row and
        recover its exit time as the entry time.

        Deliberately NOT sourced from `position_lifecycle.first_fill_at`,
        which looks equivalent but is written microseconds apart from the
        entry row's own value (…35.809 vs …35.812 on AAPL). The dashboard
        pairs entries to exits on exact string equality of
        `entry_timestamp`, so a near-miss would never join. It has to be
        the entry row's own value.

        Returns None when the uid is absent, no row for it exists, or
        the row contributes neither a risk basis nor an entry timestamp.
        Callers must treat None — and any None field — as "leave it
        NULL", never as zero.
        """
        if not position_uid or not os.path.exists(self._path):
            return None
        try:
            conn = self._ensure_db()
            conn.row_factory = sqlite3.Row
            # Lowest id for the uid is the entry: exits and stops are
            # always written after it. Side is deliberately not filtered
            # on — the entry side is a strategy concern, not this
            # lookup's (spread closes are side='buy').
            row = conn.execute(
                "SELECT initial_stop_loss, initial_risk_per_share, "
                "entry_timestamp, entry_reference_price "
                "FROM trades "
                "WHERE position_uid = ? "
                "AND (? IS NULL OR order_id IS NULL OR order_id != ?) "
                "ORDER BY id LIMIT 1",
                (position_uid, exclude_order_id, exclude_order_id),
            ).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        risk_per_share = row["initial_risk_per_share"]
        if risk_per_share is not None:
            try:
                risk_per_share = float(risk_per_share)
            except (TypeError, ValueError):
                risk_per_share = None
            else:
                if not math.isfinite(risk_per_share) or risk_per_share <= 0:
                    risk_per_share = None
        entry_timestamp = row["entry_timestamp"]
        if risk_per_share is None and not entry_timestamp:
            return None
        return {
            "initial_stop_loss": (
                row["initial_stop_loss"] if risk_per_share is not None else None
            ),
            "initial_risk_per_share": risk_per_share,
            "entry_timestamp": entry_timestamp,
            "entry_reference_price": row["entry_reference_price"],
        }

    def read_lifecycle_entry_basis(self, position_uid: str | None) -> float | None:
        """Return ``position_lifecycle.avg_entry_price`` for ``position_uid``.

        The lifecycle substrate records the broker entry fill basis at
        ``mark_open`` and keeps it after the row reaches a terminal
        status, so it stays valid even when the trade-log replay basis
        is unavailable or traces to a reference price. Returns None when
        the uid is absent, the row has no positive finite basis, or the
        table can't be read.
        """
        if not position_uid or not os.path.exists(self._path):
            return None
        try:
            conn = self._ensure_db()
            row = conn.execute(
                "SELECT avg_entry_price FROM position_lifecycle "
                "WHERE position_uid = ?",
                (position_uid,),
            ).fetchone()
        except sqlite3.Error:
            return None
        if row is None or row[0] is None:
            return None
        basis = float(row[0])
        if not math.isfinite(basis) or basis <= 0:
            return None
        return basis

    def _resolve_entry_fill_basis(
        self,
        *,
        symbol: str,
        strategy: str,
        context: dict | None,
        position_uid: str | None,
        caller: str,
    ) -> float | None:
        """Resolve the broker-fill entry basis for a close/stop writer.

        Priority:
          1. Replay basis whose provenance is purely broker fills.
          2. ``position_lifecycle.avg_entry_price`` via ``position_uid``.
          3. None — and if a reference-tainted replay basis exists, a
             CRITICAL log explains why it was refused rather than
             silently booked (PLAN "Durable Design Decisions": realized
             P&L uses broker fill cost basis, never reference prices).
        """
        replay_basis = 0.0
        replay_source = None
        if context is not None:
            replay_basis = float(context.get("entry_fill_price") or 0.0)
            replay_source = context.get("entry_fill_price_source")
        if replay_basis > 0 and replay_source == ENTRY_BASIS_BROKER_FILL:
            return replay_basis
        lifecycle_basis = self.read_lifecycle_entry_basis(position_uid)
        if lifecycle_basis is not None:
            logger.info(
                f"{symbol} [{strategy}] {caller}: trade-log replay basis "
                f"unavailable (source={replay_source}) — using lifecycle "
                f"avg_entry_price ${lifecycle_basis:.2f} for "
                f"{position_uid}"
            )
            return lifecycle_basis
        if replay_basis > 0:
            logger.critical(
                f"{symbol} [{strategy}] {caller}: entry basis "
                f"${replay_basis:.2f} traces to entry_reference_price "
                f"(source={replay_source}) and no lifecycle "
                f"avg_entry_price is available — leaving realized_pnl "
                f"NULL instead of booking against a reference price. "
                f"The row needs a manual UPDATE once the broker entry "
                f"fill is known (see PR #82 for the repair pattern)."
            )
        else:
            # No replay basis at all (no open entry state) and no
            # lifecycle row — the exit row will carry a NULL
            # realized_pnl that the allocator gate never counts, so the
            # cause must be traceable from the log.
            logger.warning(
                f"{symbol} [{strategy}] {caller}: no entry basis "
                f"available — the trade-log replay has no open entry "
                f"fill for this position and no position_lifecycle row "
                f"matches position_uid={position_uid or '(none)'}; "
                f"realized_pnl will be NULL for this exit row and the "
                f"allocator drawdown gate will not count it."
            )
        return None

    def has_recorded_order_id(self, order_id: str | None) -> bool:
        """True if the trade log already contains ``order_id``."""
        if not order_id or not os.path.exists(self._path):
            return False
        try:
            conn = self._ensure_db()
        except sqlite3.Error:
            return False
        cursor = conn.execute(
            "SELECT 1 FROM trades WHERE order_id = ? LIMIT 1",
            (order_id,),
        )
        return cursor.fetchone() is not None

    def has_recorded_spread_fill(
        self,
        *,
        order_id: str | None,
        position_id: str,
    ) -> bool:
        """True when both legs of an MLEG fill are durably recorded.

        Lifecycle order state is deliberately not consulted here: a broker
        order can become terminal before the specialized spread accounting
        path records P&L and releases ownership.  ``log_spread_fill`` commits
        both legs atomically, so two distinct symbols are the completion
        receipt for replay idempotency.
        """
        if not order_id or not os.path.exists(self._path):
            return False
        try:
            conn = self._ensure_db()
        except sqlite3.Error:
            return False
        row = conn.execute(
            "SELECT COUNT(DISTINCT symbol) FROM trades "
            "WHERE order_id = ? AND position_id = ? "
            "AND position_type = 'spread'",
            (order_id, position_id),
        ).fetchone()
        return bool(row and int(row[0] or 0) >= 2)

    def _read_single_leg_open_state(self) -> dict[str, dict[str, Any]]:
        """Return open state keyed by symbol, including weighted fill basis.

        The replay is chronological (event timestamp, then id) — NOT
        insertion order. Reconciliation backfills missed exit rows with
        higher ids but earlier execution timestamps; an id-ordered
        replay applied such an exit after a subsequent re-entry and
        blended two adjacent positions of the same symbol into one
        weighted basis (the QCOM trade-320 corruption).
        """
        if not os.path.exists(self._path):
            return {}
        try:
            conn = self._ensure_db()
        except sqlite3.Error:
            return {}
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            "SELECT id, timestamp, symbol, strategy, side, qty, filled_qty, "
            "stop_price, avg_fill_price, entry_reference_price, "
            "initial_stop_loss, initial_risk_per_share, entry_timestamp "
            "FROM trades "
            "WHERE status IN ('filled', 'partial') "
            "AND (position_type IS NULL OR position_type != 'spread')"
        )
        return replay_single_leg_rows(cursor.fetchall())

    def read_latest_open_entry_context(
        self, *, symbol: str, strategy: str
    ) -> dict | None:
        """Public wrapper for the latest open entry context lookup."""
        return self._read_latest_open_entry_context(symbol=symbol, strategy=strategy)
