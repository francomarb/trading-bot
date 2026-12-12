"""
Broker integration & order execution (Phase 7).

`AlpacaBroker` is the sole component in the system that talks to Alpaca for
order placement. Its `place_order` signature accepts only a `RiskDecision`,
so the Phase 6 risk gate cannot be bypassed — unsafe orders are structurally
impossible.

Contract guarantees
-------------------
1. **Risk gate enforcement.** `place_order(decision)` requires a `RiskDecision`
   instance; any other type raises `TypeError` immediately. There is no
   `place_raw_order` escape hatch on this class.

2. **Stop attached at submission.** Entries are submitted as Alpaca
   `order_class="oto"` (one-triggers-other) with a `stop_loss` leg. The stop
   is live as soon as the entry fills — there is no window where a position
   exists without a stop.

3. **Typed, terminal results.** `place_order` polls the order until it
   reaches a terminal state (filled / rejected / canceled) or the timeout
   elapses. The return is always an `OrderResult` with a defined
   `OrderStatus` — never a raw Alpaca object.

4. **Source of truth = the broker.** `sync_with_broker()` returns a snapshot
   of account / positions / open orders straight from Alpaca. Phase 8's
   engine calls this on every cycle and on startup before any decision.

5. **Bounded transport.** alpaca-py owns its native 429/504 retries. Safe
   reads have one small outer retry budget for uncovered transport/5xx
   failures; mutations are never blindly repeated by the bot.

Hard-risk exits (engine-initiated stop-outs, kill-switch liquidations) go
through `close_position`, which always uses MARKET regardless of the
strategy's preferred order type.

SDK: alpaca-py (official, replaces deprecated alpaca-trade-api).
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
import warnings
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, Callable
from urllib.parse import quote

if TYPE_CHECKING:
    from execution.stream import StreamManager
    from engine.lifecycle import PositionLifecycleStore
    from engine.lifecycle_orders import PositionLifecycleOrdersStore
    from execution.mleg_close import MlegCloseScheduler, MlegQuote
    from execution.mleg_entry import MlegEntryWalk

from execution.options_executor import (
    OptionsExecutionWorker,
    SpreadExecutionWorker,
    SpreadLeg,
    build_mleg_request,
)
with warnings.catch_warnings():
    warnings.filterwarnings(
        "ignore",
        message=r"websockets\.legacy is deprecated.*",
        category=DeprecationWarning,
    )
    from alpaca.common.exceptions import APIError
    from alpaca.trading.client import TradingClient
    from alpaca.trading.enums import (
        AssetClass,
        AssetStatus,
        OrderClass as AlpacaOrderClass,
        OrderSide as AlpacaOrderSide,
        OrderStatus as AlpacaOrderStatus,
        OrderType as AlpacaOrderType,
        QueryOrderStatus,
        TimeInForce,
    )
    from alpaca.trading.requests import (
        GetAssetsRequest,
        GetOrderByIdRequest,
        GetOrdersRequest,
        GetPortfolioHistoryRequest,
        LimitOrderRequest,
        MarketOrderRequest,
        ReplaceOrderRequest,
        StopLimitOrderRequest,
        StopOrderRequest,
        StopLossRequest,
    )
from loguru import logger
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import Timeout as RequestsTimeout

from utils.alpaca_transport import configure_alpaca_client, is_ambiguous_write_error

import math

from config import settings
from config.settings import (
    ALPACA_API_KEY,
    ALPACA_PAPER,
    ALPACA_SECRET_KEY,
    DRY_RUN,
    FRACTIONAL_ENABLED,
    ORDER_CANCEL_CONFIRM_TIMEOUT_SECONDS,
    ORDER_CONFIRM_TIMEOUT_SECONDS,
    RESTING_ENTRY_CONFIRM_TIMEOUT_SECONDS,
)
from risk.manager import AccountState, Position, RiskDecision, Side
from risk.models import ProtectionModel
from strategies.base import OrderType


# ── Public types ─────────────────────────────────────────────────────────────


class BrokerError(Exception):
    """Raised when the broker itself cannot service a request (vs. the broker
    *rejecting* an order, which yields an `OrderResult(REJECTED, ...)`)."""


class OrderStatus(str, Enum):
    """Terminal + intermediate states for an `OrderResult`.

    Terminal: FILLED, PARTIAL, REJECTED, CANCELED, TIMEOUT, UNKNOWN.
    Non-terminal (only seen if the caller skips polling): ACCEPTED, PENDING.
    """

    ACCEPTED = "accepted"        # broker has the order, not yet working
    PENDING = "pending"          # working but not filled
    FILLED = "filled"            # fully filled — terminal
    PARTIAL = "partial"          # partial fill whose remainder is conclusively terminal
    REJECTED = "rejected"        # broker rejected — terminal
    CANCELED = "canceled"        # canceled before/during fill — terminal
    TIMEOUT = "timeout"          # poll deadline exceeded — terminal (caller decides next step)
    UNKNOWN = "unknown"          # submitted, but terminal state could not be confirmed


# Alpaca status → our enum. Anything not listed maps to PENDING and we keep polling.
_ALPACA_TERMINAL: dict[str, OrderStatus] = {
    "filled": OrderStatus.FILLED,
    # Alpaca's partially_filled state is still working.  Polling handles it
    # specially and only returns local PARTIAL at its deadline; callers that
    # need a safe residual must then cancel/settle the remainder.
    "partially_filled": OrderStatus.PARTIAL,
    "canceled": OrderStatus.CANCELED,
    "expired": OrderStatus.CANCELED,
    "rejected": OrderStatus.REJECTED,
    "done_for_day": OrderStatus.CANCELED,
    "replaced": OrderStatus.CANCELED,
    "stopped": OrderStatus.FILLED,
}


@dataclass(frozen=True)
class OrderResult:
    """Outcome of `place_order`. Status is always defined."""

    status: OrderStatus
    order_id: str | None
    symbol: str
    requested_qty: float
    filled_qty: float
    avg_fill_price: float | None
    raw_status: str | None     # Alpaca's status string (for logging/debug)
    message: str = ""          # human-readable summary or error text
    submitted_at: datetime | None = None
    filled_at: datetime | None = None
    # Operator Controls Phase A — immutable lifecycle ID generated at
    # order-build time by `engine.lifecycle.new_position_uid()`. Carried
    # back to the engine so trade-log rows can be tagged with it. Always
    # populated for new entries; None for legacy callers that haven't
    # passed a lifecycle store through (e.g. close paths in Phase A,
    # tests that construct OrderResult directly).
    position_uid: str | None = None
    # PLAN 11.53 — the protective stop price this order actually left at
    # the broker. Set by every entry path that submits one, because the
    # price differs by path: OTO brackets attach the stop BEFORE the fill
    # at the reference-derived level, while the fractional and
    # capped-rebuild paths submit it AFTER and re-anchor it to the fill.
    # The trade log must record the order that exists rather than
    # re-deriving one from the decision — inferring it logged a stop of
    # 145.05 for a whole-share MARKET entry whose broker child sat at
    # 145.00.
    #
    # `placed_stop_price` alone cannot carry the answer, because None has
    # two very different meanings. `stop_placement_reported` separates
    # them:
    #
    #   reported=False  — this path said nothing about a stop (legacy
    #                     callers, recovery rows, tests). Consumers fall
    #                     back to `decision.stop_price`.
    #   reported=True   — this path is authoritative. A price means that
    #                     stop exists; None means **no stop was placed**,
    #                     which happens on a fractional entry under one
    #                     whole share (Alpaca stops require whole shares)
    #                     or when the stop submission was rejected.
    #
    # Collapsing the two let an unprotected fractional fill record a stop
    # that had never been submitted — the same class of lie this field
    # was added to remove.
    placed_stop_price: float | None = None
    stop_placement_reported: bool = False
    # Typed interpretation of stop absence. ``not_required`` is healthy for
    # SIGNAL_EXIT_ONLY; ``failed`` is degraded for BROKER_STOP.
    protection_status: str = "unknown"

    @property
    def is_terminal(self) -> bool:
        return self.status in {
            OrderStatus.FILLED,
            OrderStatus.PARTIAL,
            OrderStatus.REJECTED,
            OrderStatus.CANCELED,
            OrderStatus.TIMEOUT,
            OrderStatus.UNKNOWN,
        }


@dataclass(frozen=True)
class OpenOrder:
    """Lightweight projection of an Alpaca open order."""

    order_id: str
    symbol: str
    side: Side
    qty: float
    order_type: OrderType
    status: str          # raw alpaca status (open / accepted / pending_new / ...)
    submitted_at: datetime
    limit_price: float | None
    stop_price: float | None
    client_order_id: str | None = None
    time_in_force: str | None = None
    order_class: str | None = None


@dataclass(frozen=True)
class BrokerSnapshot:
    """Snapshot returned by `sync_with_broker` — used by the Phase 8 engine."""

    account: AccountState
    open_orders: list[OpenOrder] = field(default_factory=list)
    fetched_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )


@dataclass(frozen=True)
class ClosedOrderInfo:
    """Typed projection of a broker historical order used for reconciliation."""

    order_id: str
    client_order_id: str | None
    symbol: str
    side: Side
    order_type: str | None
    status: OrderStatus
    raw_status: str
    qty: float
    filled_qty: float
    avg_fill_price: float | None
    stop_price: float | None
    submitted_at: datetime | None
    filled_at: datetime | None


@dataclass(frozen=True)
class OptionQuote:
    """Latest two-sided option quote used to validate stop ratchets."""

    symbol: str
    bid_price: float
    ask_price: float
    timestamp: datetime


@dataclass(frozen=True)
class BrokerOrderAuditSnapshot:
    """Read-only Alpaca order state captured around a replacement decision."""

    order_id: str
    status: str | None
    stop_price: float | None
    qty: float | None
    time_in_force: str | None
    submitted_at: datetime | None
    updated_at: datetime | None
    replaced_at: datetime | None
    filled_at: datetime | None
    filled_avg_price: float | None
    replaces_order_id: str | None
    raw_json: str
    fetch_started_at: datetime
    fetch_ended_at: datetime
    latency_ms: float


# ── Broker ───────────────────────────────────────────────────────────────────


class AlpacaBroker:
    """
    Thin wrapper around `alpaca-py` TradingClient that enforces the risk gate
    and normalises responses into typed dataclasses.

    The instance is cheap; create one per session. Tests inject a mock client
    via the `client` constructor argument.
    """

    def active_equity_asset_ids(self) -> dict[str, str]:
        """Read current Alpaca asset IDs with one catalog request."""
        # Use the SDK transport directly. Validation of the full Asset model
        # can reject the entire catalog when Alpaca adds an exchange enum.
        request = GetAssetsRequest(
            asset_class=AssetClass.US_EQUITY, status=AssetStatus.ACTIVE,
        )
        assets = self._api.get("/assets", request.to_request_fields())
        return {asset["symbol"]: str(uuid.UUID(asset["id"])) for asset in assets}

    def current_equity_asset_id(self, symbol: str) -> str:
        """Verify the active asset ID before resolving a historical cache."""
        asset = self._api.get(f"/assets/{quote(symbol, safe='')}")
        if asset["status"] != AssetStatus.ACTIVE or asset["class"] != AssetClass.US_EQUITY:
            raise ValueError(f"{symbol}: Alpaca does not report an active US equity")
        if asset["symbol"] != symbol:
            raise ValueError(f"{symbol}: Alpaca returned a different symbol")
        return str(uuid.UUID(asset["id"]))

    def __init__(
        self,
        *,
        client: TradingClient | None = None,
        max_attempts: int = 5,
        base_delay: float = 1.0,
        time_in_force: str = "gtc",
        stream_manager: "StreamManager | None" = None,
        dry_run: bool | None = None,
        lifecycle_store: "PositionLifecycleStore | None" = None,
        lifecycle_orders_store: "PositionLifecycleOrdersStore | None" = None,
        entry_allowed: Callable[[], bool] | None = None,
        option_data_client: object | None = None,
    ) -> None:
        self._api = client or configure_alpaca_client(
            TradingClient(
                api_key=ALPACA_API_KEY,
                secret_key=ALPACA_SECRET_KEY,
                paper=ALPACA_PAPER,
            )
        )
        self._max_attempts = max_attempts
        self._base_delay = base_delay
        self._time_in_force = time_in_force
        self._stream_manager = stream_manager
        # Operator Controls Phase A — optional store. When set, the
        # broker writes lifecycle rows for each new entry (best-effort,
        # wrapped in try/except so persistence failure never aborts an
        # order). When None (legacy callers, tests), all lifecycle
        # writes are silently skipped and behavior is byte-for-byte
        # unchanged from before Phase A.
        self._lifecycle_store = lifecycle_store
        # Foundation commit 6 — per-order substrate. Optional, same wiring
        # discipline as `_lifecycle_store`: None means no-op so legacy
        # tests / callers stay byte-for-byte identical. When wired, every
        # successful entry submission also stamps a `position_lifecycle_orders`
        # row at status='pending' alongside the position-level row, and
        # populates the broker-assigned order_id on submit return.
        self._lifecycle_orders_store = lifecycle_orders_store
        self._entry_allowed = entry_allowed
        self._option_data_api = option_data_client
        # Dry-run: log orders but never submit. Defaults to settings.DRY_RUN.
        self._dry_run: bool = dry_run if dry_run is not None else DRY_RUN
        # Async option fills reported by OptionsExecutionWorker threads.
        # Drained by TradingEngine each cycle via drain_option_fills().
        self._pending_option_fills: list[tuple] = []
        self._pending_option_lock = threading.Lock()
        # PR #60 round 2 fix (finding 2): per-order substrate attaches
        # produced by background worker threads must NOT touch the
        # shared sqlite3 connection directly (check_same_thread=True).
        # Workers enqueue (client_order_id, broker_order_id,
        # submitted_at) tuples here; TradingEngine drains them once
        # per cycle on the connection-owning main thread via
        # drain_lifecycle_attaches(). Same pattern as the existing
        # _pending_option_fills queue.
        self._pending_lifecycle_attaches: list[tuple[str, str, str | None]] = []
        self._pending_lifecycle_attaches_lock = threading.Lock()
        # §10.7 fix-up — separate queue for spread close per-submit
        # attaches. The single-leg queue's drain calls
        # `attach_broker_order_id` (strict: order_id immutable);
        # spread closes use the walk-step variant
        # (`attach_or_update_order_id_for_walk_step`) which permits
        # overwrites while the row is non-terminal so each step's
        # broker order_id replaces the previous one. Sharing the
        # queue would require a kind discriminator on every tuple;
        # a separate queue is cleaner.
        self._pending_lifecycle_close_attaches: list[
            tuple[str, str, str | None]
        ] = []
        # Async MLEG combo fills reported by SpreadExecutionWorker threads.
        # Drained by TradingEngine each cycle via drain_spread_fills().
        self._pending_spread_fills: list[tuple] = []
        self._pending_spread_lock = threading.Lock()
        if self._stream_manager is not None:
            self._stream_manager.set_order_lookup_callbacks(
                by_id=self._stream_lookup_order_by_id,
                by_client_id=self._stream_lookup_order_by_client_id,
            )

    @property
    def entry_time_in_force(self) -> str:
        """Return the effective TIF used by ordinary equity entries."""
        return "day" if self._time_in_force == "day" else "gtc"

    def _entries_allowed(self) -> bool:
        """Return whether a new opening order may be submitted right now."""
        callback = getattr(self, "_entry_allowed", None)
        return callback is None or callback()

    def bind_entry_guard(self, callback: Callable[[], bool]) -> bool:
        """
        Install an entry-submit guard.

        Returns True when the new callback was installed in addition to
        any existing guard. PR-65 review [Q] (Phase B): previous
        semantics no-op'd when an explicit guard was already configured,
        which would silently disable the engine's Phase B pause-entries
        check in any deployment that constructed AlpacaBroker with its
        own `entry_allowed=...`. Production (`forward_test.py` /
        `main.py`) never passes one, so the bare-bind path remains
        correct; this change keeps both guards composed (AND) when an
        explicit one exists so policy can never weaken — both must
        allow entry for entry to be allowed.
        """
        existing = getattr(self, "_entry_allowed", None)
        if existing is None:
            self._entry_allowed = callback
            return True
        # Compose. AND semantics: entries blocked when EITHER guard
        # returns False. Strictly cannot weaken the existing policy.
        def _composed(_a=existing, _b=callback) -> bool:
            try:
                if not _a():
                    return False
            except Exception:
                return False
            try:
                return bool(_b())
            except Exception:
                return False
        self._entry_allowed = _composed
        return True

    @staticmethod
    def _entry_halt_result(symbol: str, requested_qty: float) -> OrderResult:
        return OrderResult(
            status=OrderStatus.REJECTED,
            order_id=None,
            symbol=symbol,
            requested_qty=requested_qty,
            filled_qty=0,
            avg_fill_price=None,
            raw_status="risk_halted",
            message="entry blocked: global risk halt active",
        )

    # ── Lifecycle helpers (Operator Controls Phase A) ───────────────────
    #
    # Lifecycle creation is optional only for legacy callers that do not wire
    # a store. Once a store is configured, every entry path fails closed when
    # `_lifecycle_begin` returns None: submitting without the uid would bypass
    # restart ownership, operator controls, and cohort accounting.

    def _lifecycle_begin(
        self,
        *,
        decision: "RiskDecision",
        client_order_id: str,
        position_type: str = "single_leg",
        owner_key: str | None = None,
    ) -> str | None:
        """Generate a position_uid and write a `pending` lifecycle row
        before the broker submission. Returns the uid (or None if no
        store is configured / persistence failed)."""
        if self._lifecycle_store is None:
            return None
        try:
            from engine.lifecycle import new_position_uid
            uid = new_position_uid()
            # A single-leg owner key is the exact broker aggregation key.
            # For equities that is the ticker; for options it is the full OCC
            # contract.  The logical engine identity remains position_uid.
            self._lifecycle_store.create_pending(
                position_uid=uid,
                symbol=decision.symbol,
                owner_key=owner_key or decision.symbol,
                strategy=decision.strategy_name,
                strategy_version=decision.strategy_version,
                strategy_config_hash=decision.strategy_config_hash,
                bot_git_commit=decision.bot_git_commit,
                entry_regime=decision.entry_regime,
                position_type=position_type,
                entry_qty=float(decision.qty),
                entry_client_order_id=client_order_id,
                sizing_model=decision.sizing_model,
                protection_model=decision.protection_model,
                approved_notional_dollars=decision.approved_notional_dollars,
                stated_leverage_multiplier=decision.stated_leverage_multiplier,
                stress_exposure_multiplier=decision.stress_exposure_multiplier,
                stated_effective_exposure_dollars=(
                    decision.stated_effective_exposure_dollars
                ),
                stress_effective_exposure_dollars=(
                    decision.stress_effective_exposure_dollars
                ),
            )
            return uid
        except Exception as exc:
            logger.warning(
                f"lifecycle.create_pending failed for {decision.symbol} "
                f"({decision.strategy_name}): {exc}"
            )
            return None

    def _reject_missing_lifecycle_identity(
        self,
        decision: "RiskDecision",
    ) -> OrderResult:
        """Build the fail-closed result for a configured lifecycle failure."""
        logger.error(
            f"{decision.symbol} ({decision.strategy_name}): equity entry "
            "refused before submission — no durable lifecycle identity "
            "(create_pending failed)"
        )
        return OrderResult(
            status=OrderStatus.REJECTED,
            order_id=None,
            symbol=decision.symbol,
            requested_qty=decision.qty,
            filled_qty=0,
            avg_fill_price=None,
            raw_status=None,
            message="entry refused — durable lifecycle identity unavailable",
            position_uid=None,
        )

    def _lifecycle_mark_filled(
        self,
        *,
        position_uid: str | None,
        result: OrderResult,
    ) -> None:
        """Best-effort lifecycle transition after the broker reaches a
        terminal outcome for an entry order.

        Handles every terminal status that ``_wait_for_fill`` /
        ``_unknown_after_submit`` can return:

          - FILLED with qty>0       → mark_open
          - PARTIAL with qty>0      → mark_partially_filled
          - CANCELED/REJECTED, qty=0→ mark_canceled (zero-fill cancel
                                       after broker acceptance)
          - CANCELED/REJECTED, qty>0→ leave as partially_filled at the
                                       filled qty (proposal §8.1 — a
                                       partial-then-cancel must NOT
                                       become 'canceled')
          - TIMEOUT/UNKNOWN         → leave the lifecycle row alone so
                                       the next startup reconciliation
                                       observes broker truth

        Without this discipline the pending row leaks indefinitely
        whenever Alpaca terminally rejects after accepting submission.
        """
        if position_uid is None or self._lifecycle_store is None:
            return
        filled_qty = float(result.filled_qty or 0.0)
        avg = result.avg_fill_price
        try:
            if result.status is OrderStatus.FILLED and avg is not None and filled_qty > 0:
                self._lifecycle_store.mark_open(
                    position_uid=position_uid,
                    avg_entry_price=float(avg),
                    current_qty=filled_qty,
                )
            elif result.status is OrderStatus.PARTIAL and avg is not None and filled_qty > 0:
                self._lifecycle_store.mark_partially_filled(
                    position_uid=position_uid,
                    avg_entry_price=float(avg),
                    current_qty=filled_qty,
                )
            elif result.status in {OrderStatus.CANCELED, OrderStatus.REJECTED}:
                if filled_qty > 0 and avg is not None:
                    # Partial fill then broker-side cancel — proposal
                    # §8.1: must stay open/partially_filled. Update the
                    # row to reflect the realized partial.
                    self._lifecycle_store.mark_partially_filled(
                        position_uid=position_uid,
                        avg_entry_price=float(avg),
                        current_qty=filled_qty,
                    )
                else:
                    # Zero fills — clean cancel of the pending row.
                    self._lifecycle_store.mark_canceled(
                        position_uid=position_uid,
                    )
            # TIMEOUT / UNKNOWN — leave the row pending so a future
            # reconcile pass observes broker truth and acts on it.
        except Exception as exc:
            logger.warning(
                f"lifecycle.mark_filled failed for {position_uid}: {exc}"
            )

    def _lifecycle_mark_canceled(self, position_uid: str | None) -> None:
        """Best-effort cancel transition for zero-fill rejections.
        Safe to call even if the row had partial fills — the store's
        own §8.1 invariant will refuse the transition in that case
        and we log + move on."""
        if position_uid is None or self._lifecycle_store is None:
            return
        try:
            self._lifecycle_store.mark_canceled(position_uid=position_uid)
        except Exception as exc:
            logger.warning(
                f"lifecycle.mark_canceled skipped for {position_uid}: {exc}"
            )

    # ── Per-order substrate (foundation commit 6) ───────────────────────
    #
    # Same try/except → logger.warning discipline as the position-level
    # helpers above. When ``self._lifecycle_orders_store is None`` (legacy
    # callers, tests not exercising the substrate), every call here is a
    # no-op and behavior is byte-for-byte identical to pre-commit-6.

    def _lifecycle_orders_insert_pending(
        self,
        *,
        position_uid: str | None,
        role: str,
        client_order_id: str,
        decision: "RiskDecision",
        order_class: str,
        time_in_force: str,
        intended_stop_price: float | None = None,
        intended_trigger_price: float | None = None,
        intended_limit_price: float | None = None,
        parent_order_id: str | None = None,
        replaces_order_id: str | None = None,
        slippage_benchmark_price: float | None = None,
        slippage_benchmark_kind: str | None = None,
        slippage_benchmark_timestamp: str | None = None,
        slippage_measurement_quality: str | None = None,
    ) -> None:
        """Write a `position_lifecycle_orders` row at status='pending'
        before the broker submission goes out.

        Mirrors `_lifecycle_begin`'s position-level pending stamp but at
        the per-order grain so `apply_order_event` has a row to advance
        when the WebSocket / cycle / startup reconciliation paths
        observe broker reality.

        No-op when the store isn't wired or `position_uid` is None
        (broker is operating without lifecycle persistence).

        PR #60 round 2 fix (findings 3 + 4) — exception policy:

        This runs BEFORE the broker submit. Once a lifecycle_orders
        store is configured, ALL persistence failures here fail
        closed:

          - sqlite3.IntegrityError (duplicate client_order_id, FK
            miss, partial-UNIQUE conflict): caller-bug invariant
            violation; investigate before retry.
          - ValueError (invalid role / qty / origin_kind): caller
            bug; the substrate refused the input.
          - Any other Exception (disk full, locked DB, transient
            I/O): there is no recoverable "next pass" because
            without a row in position_lifecycle_orders, apply_order
            _event has nothing to compare-and-set against on the
            stream / cycle / startup paths. Failing closed surfaces
            the substrate health issue before any broker action.

        Round 2 finding 3 fix: on ALL fail-closed paths, the caller's
        already-committed position_lifecycle pending row is rolled
        back via ``_lifecycle_mark_canceled`` BEFORE re-raising so we
        don't leak the owner-key lock to the operator CLI. The
        rollback runs in a try/except that suppresses any error
        (best-effort cleanup) so the original exception is what
        propagates.

        The optional-store path (``self._lifecycle_orders_store is
        None``) preserves the legacy no-op behavior for tests and
        legacy callers that don't wire the substrate.
        """
        if self._lifecycle_orders_store is None or position_uid is None:
            return
        try:
            self._lifecycle_orders_store.insert_pending(
                position_uid=position_uid,
                role=role,
                client_order_id=client_order_id,
                order_type=decision.order_type.value,
                order_class=order_class,
                time_in_force=time_in_force,
                side=decision.side.value,
                intended_qty=float(decision.qty),
                intended_stop_price=intended_stop_price,
                intended_trigger_price=intended_trigger_price,
                intended_limit_price=intended_limit_price,
                sizing_model=decision.sizing_model,
                protection_model=decision.protection_model,
                approved_notional_dollars=decision.approved_notional_dollars,
                risk_budget_dollars=decision.risk_budget_dollars,
                approved_risk_dollars=decision.approved_risk_dollars,
                risk_clip_kind=decision.risk_clip_kind,
                applied_size_multiplier=decision.applied_size_multiplier,
                stated_leverage_multiplier=decision.stated_leverage_multiplier,
                stress_exposure_multiplier=decision.stress_exposure_multiplier,
                stated_effective_exposure_dollars=(
                    decision.stated_effective_exposure_dollars
                ),
                stress_effective_exposure_dollars=(
                    decision.stress_effective_exposure_dollars
                ),
                parent_order_id=parent_order_id,
                replaces_order_id=replaces_order_id,
                slippage_benchmark_price=slippage_benchmark_price,
                slippage_benchmark_kind=slippage_benchmark_kind,
                slippage_benchmark_timestamp=slippage_benchmark_timestamp,
                slippage_measurement_quality=slippage_measurement_quality,
                entry_reference_price=float(decision.entry_reference_price),
                stop_anchor=decision.stop_anchor,
            )
        except Exception as exc:
            # Roll back the position-level pending row so the owner-key
            # lock isn't leaked. _lifecycle_mark_canceled handles the
            # store-is-None case and is itself wrapped in try/except,
            # so a cascade failure here cannot mask the original
            # exception we're about to re-raise.
            try:
                self._lifecycle_mark_canceled(position_uid)
            except Exception:
                pass
            if isinstance(exc, sqlite3.IntegrityError):
                logger.critical(
                    f"lifecycle_orders.insert_pending REFUSED for "
                    f"{decision.symbol} ({client_order_id}): {exc} — "
                    f"foundation-substrate invariant violation; "
                    f"aborting submit + rolling back position lock."
                )
            elif isinstance(exc, ValueError):
                logger.critical(
                    f"lifecycle_orders.insert_pending REJECTED for "
                    f"{decision.symbol} ({client_order_id}): {exc} — "
                    f"caller passed invalid role / qty / origin_kind; "
                    f"rolling back position lock."
                )
            else:
                logger.critical(
                    f"lifecycle_orders.insert_pending FAILED for "
                    f"{decision.symbol} ({client_order_id}): "
                    f"{type(exc).__name__}: {exc} — aborting submit "
                    f"+ rolling back position lock. With substrate "
                    f"configured there is no recoverable next pass."
                )
            raise

    def _lifecycle_orders_attach_order_id(
        self,
        *,
        client_order_id: str,
        order_id: str,
        submitted_at: str | None = None,
    ) -> None:
        """Populate the broker-assigned `order_id` on the matching
        pending row.

        PR #60 commit 9 fix D — exception policy: this runs AFTER the
        broker submit returns success. The order is already live at
        Alpaca; raising here would leave it un-tracked but un-cancelable
        from the bot's side, which is worse than the recovery cost. Any
        exception is logged at CRITICAL level (so an oncall alert
        fires) and absorbed — the next cycle reconciliation will
        attempt to attach the order_id on its own via client_order_id
        lookup.
        """
        if self._lifecycle_orders_store is None:
            return
        try:
            self._lifecycle_orders_store.attach_broker_order_id(
                client_order_id=client_order_id,
                order_id=order_id,
                submitted_at=submitted_at,
            )
        except Exception as exc:
            logger.critical(
                f"lifecycle_orders.attach_broker_order_id FAILED for "
                f"{client_order_id} → {order_id}: {exc}. The broker "
                f"order is live; cycle reconciliation will retry the "
                f"attach. Investigate substrate health."
            )

    def _lifecycle_orders_record_stop(
        self,
        *,
        position_uid: str | None,
        role: str,
        client_order_id: str,
        broker_order_id: str | None,
        stop_price: float,
        qty: float,
        parent_order_id: str | None,
        order_class: str,
        replaces_order_id: str | None = None,
        time_in_force: str = "gtc",
        order_type: str = "stop",
    ) -> None:
        """Insert + attach a stop-side substrate row in one call.

        Used by every stop-creation path that has the broker
        order_id in hand at write time:

          - role='protective_stop' (P-4): bracket OTO child,
            fractional standalone GTC, repair flow.
          - role='replacement_stop' (P-5): broker-supported stop
            replacements such as option trailing-stop ratchets.
            Alpaca-verified 2026-07-09: equity OTO children are not
            promoted by changing time_in_force; those are canceled
            and rebuilt as standalone GTC protective_stop rows.

        POST-submit semantics — the broker stop is already live when
        this runs. Any IntegrityError / FK / I/O failure here is
        logged CRITICAL and absorbed: raising would leave the broker
        stop tracked only in the legacy `option_trailing_stops` /
        `_stop_legs` paths, which is exactly the state the
        foundation is trying to eliminate. Cycle reconciliation will
        pick it up on the next pass.

        No-op when the store isn't wired or position_uid is None
        (broker is operating without lifecycle persistence)."""
        if self._lifecycle_orders_store is None or position_uid is None:
            return
        try:
            self._lifecycle_orders_store.insert_pending(
                position_uid=position_uid,
                role=role,
                client_order_id=client_order_id,
                order_type=order_type,
                order_class=order_class,
                time_in_force=time_in_force,
                side="sell",
                intended_qty=float(qty),
                intended_stop_price=float(stop_price),
                parent_order_id=parent_order_id,
                replaces_order_id=replaces_order_id,
            )
            if broker_order_id is not None:
                self._lifecycle_orders_store.attach_broker_order_id(
                    client_order_id=client_order_id,
                    order_id=broker_order_id,
                )
        except Exception as exc:
            logger.critical(
                f"lifecycle_orders.{role} FAILED for "
                f"{client_order_id} → {broker_order_id}: {exc}. The "
                f"broker stop is live; cycle reconciliation will "
                f"retry. Investigate substrate health."
            )

    def _lifecycle_orders_record_protective_stop(
        self,
        *,
        position_uid: str | None,
        client_order_id: str,
        broker_order_id: str | None,
        stop_price: float,
        qty: float,
        parent_order_id: str | None,
        order_class: str,
        time_in_force: str = "gtc",
        order_type: str = "stop",
    ) -> None:
        """Thin wrapper around _lifecycle_orders_record_stop for the
        ``protective_stop`` role (P-4). Keeps the three P-4 call
        sites readable."""
        self._lifecycle_orders_record_stop(
            position_uid=position_uid,
            role="protective_stop",
            client_order_id=client_order_id,
            broker_order_id=broker_order_id,
            stop_price=stop_price,
            qty=qty,
            parent_order_id=parent_order_id,
            order_class=order_class,
            time_in_force=time_in_force,
            order_type=order_type,
        )

    def _lifecycle_orders_record_exit(
        self,
        *,
        position_uid: str | None,
        client_order_id: str,
        broker_order_id: str | None,
        qty: float,
        role: str = "exit",
        order_type: str = "market",
        order_class: str = "simple",
        time_in_force: str = "day",
        intended_limit_price: float | None = None,
        origin_kind: str = "bot",
        operator_command_uid: str | None = None,
    ) -> None:
        """Insert + attach an exit-side substrate row in one call.

        Used by every close path that has the broker order_id in
        hand at write time. Currently:

          - role='exit' (P-6): broker.close_position (full
            liquidation via Alpaca's close-position API).
          - role='partial_close' (deferred): reserved for a future
            strategy that submits a sell smaller than the position.
            No call sites today.

        POST-submit semantics — same discipline as the stop helper.
        A substrate failure here is logged CRITICAL and absorbed;
        the close has already gone to Alpaca and cycle reconciliation
        will reattempt the attach via client_order_id.

        No-op when the store isn't wired or position_uid is None."""
        if self._lifecycle_orders_store is None or position_uid is None:
            return
        try:
            self._lifecycle_orders_store.insert_pending(
                position_uid=position_uid,
                role=role,
                client_order_id=client_order_id,
                order_type=order_type,
                order_class=order_class,
                time_in_force=time_in_force,
                side="sell",
                intended_qty=float(qty),
                intended_limit_price=intended_limit_price,
                # Phase C: when the close was issued by an operator
                # command, tag the substrate row so audit + downstream
                # consumers can distinguish operator vs strategy exits.
                origin_kind=origin_kind,
                operator_command_uid=operator_command_uid,
            )
            if broker_order_id is not None:
                self._lifecycle_orders_store.attach_broker_order_id(
                    client_order_id=client_order_id,
                    order_id=broker_order_id,
                )
        except Exception as exc:
            logger.critical(
                f"lifecycle_orders.{role} FAILED for "
                f"{client_order_id} → {broker_order_id}: {exc}. The "
                f"broker exit is live; cycle reconciliation will "
                f"retry. Investigate substrate health."
            )

    # ── Retry wrapper ────────────────────────────────────────────────────

    def _with_retry(
        self, fn, *, op_desc: str = "broker call", retry_safe: bool = True
    ):
        """Call Alpaca with a bounded outer retry only for safe reads.

        alpaca-py owns its native 429/504 retries.  Mutations are attempted
        once by this layer because repeating a timed-out submit/cancel/close
        can duplicate an order; their durable client-order identity and
        reconciliation paths resolve ambiguous outcomes instead.
        """
        max_attempts = (
            min(self._max_attempts, settings.ALPACA_SAFE_READ_MAX_ATTEMPTS)
            if retry_safe
            else 1
        )
        delay = self._base_delay
        last_exc: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                return fn()
            except APIError as e:
                status = e.status_code
                last_exc = e
                retryable = (
                    retry_safe
                    and status not in {429, 504}
                    and status is not None
                    and 500 <= status < 600
                    and attempt < max_attempts
                )
                if retryable:
                    logger.warning(
                        f"{op_desc} attempt {attempt}/{max_attempts} "
                        f"failed (status={status}): {e}. Sleeping {delay:.1f}s."
                    )
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise
            except (
                RequestsConnectionError,
                RequestsTimeout,
                ConnectionError,
                TimeoutError,
            ) as e:
                last_exc = e
                if not retry_safe or attempt >= max_attempts:
                    raise
                logger.warning(
                    f"{op_desc} attempt {attempt}/{max_attempts} network "
                    f"error: {e}. Sleeping {delay:.1f}s."
                )
                time.sleep(delay)
                delay *= 2
        assert last_exc is not None
        raise last_exc

    # ── Read-side: account, positions, orders ────────────────────────────

    def get_latest_quote_midpoint(self, symbol: str) -> float | None:
        """Return the configured stock-feed midpoint at submission time.

        The request follows ``ALPACA_DATA_FEED``. With the current ``iex``
        paper configuration this is IEX BBO, not consolidated NBBO; a future
        paid ``sip`` setting switches both live stock bars and this quote path.
        The distinction matters for `10.D1`: an IEX midpoint can be
        unrepresentative of the consolidated market even when perfectly fresh.

        Thin convenience wrapper around `data.fetcher.fetch_latest_quote_midpoint`
        so the engine's entry-flow code reads as `broker.get_latest_quote_midpoint(...)`.
        Returns None on quote-fetch failure, a one-sided or crossed book,
        non-finite prices, or a quote older than
        `ARRIVAL_QUOTE_MAX_AGE_SECONDS` — never raises. A None routes the
        caller to `fallback_latest_close` / quality='fallback', keeping an
        uncertifiable reading out of the execution-quality pool.

        Used by the trading loop to capture the canonical pre-trade
        benchmark for execution-quality slippage measurement
        (arrival-price methodology per TCA practice). Equity entries
        call this immediately before submission so the eventual fill's
        slippage attribution reflects broker execution quality at the
        moment of submission, not the bar close at decision time.
        """
        from data.fetcher import fetch_latest_quote_midpoint
        return fetch_latest_quote_midpoint(symbol)

    def get_latest_option_quote(self, symbol: str) -> OptionQuote | None:
        """Return Alpaca's latest two-sided quote for one OCC option symbol.

        The official latest-option-quote endpoint is the execution-quality
        source for stop ratchets. A missing, malformed, or one-sided quote is
        returned as ``None`` so callers can retain the existing broker stop.
        """
        if not symbol:
            return None
        try:
            if self._option_data_api is None:
                from alpaca.data.historical.option import OptionHistoricalDataClient

                self._option_data_api = configure_alpaca_client(
                    OptionHistoricalDataClient(
                        ALPACA_API_KEY,
                        ALPACA_SECRET_KEY,
                    )
                )

            from alpaca.data.requests import OptionLatestQuoteRequest

            quotes = self._option_data_api.get_option_latest_quote(
                OptionLatestQuoteRequest(symbol_or_symbols=symbol)
            )
            quote = quotes.get(symbol)
            if quote is None:
                return None
            bid = float(getattr(quote, "bid_price", 0.0) or 0.0)
            ask = float(getattr(quote, "ask_price", 0.0) or 0.0)
            timestamp = getattr(quote, "timestamp", None)
            if bid <= 0 or ask <= 0 or not isinstance(timestamp, datetime):
                return None
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            return OptionQuote(
                symbol=symbol,
                bid_price=bid,
                ask_price=ask,
                timestamp=timestamp.astimezone(timezone.utc),
            )
        except Exception as exc:
            logger.warning(f"{symbol}: latest option quote fetch failed: {exc}")
            return None

    def get_order_audit_snapshot(
        self, order_id: str
    ) -> BrokerOrderAuditSnapshot | None:
        """Fetch one order and preserve its complete SDK response for audit."""
        if not order_id:
            return None
        started_at = datetime.now(timezone.utc)
        started_monotonic = time.monotonic()
        try:
            # Diagnostics must not consume the broker retry budget or delay a
            # protective-stop ratchet. One best-effort official SDK read is
            # enough; failure is recorded as missing evidence.
            order = self._api.get_order_by_id(order_id)
        except Exception as exc:
            logger.warning(f"{order_id}: order audit snapshot failed: {exc}")
            return None
        ended_at = datetime.now(timezone.utc)
        latency_ms = (time.monotonic() - started_monotonic) * 1000.0

        raw_data: object
        if hasattr(order, "model_dump"):
            raw_data = order.model_dump(mode="json")
        elif hasattr(order, "dict"):
            raw_data = order.dict()
        else:
            raw_data = getattr(order, "__dict__", {"repr": repr(order)})

        def _enum_value(value):
            return value.value if hasattr(value, "value") else value

        def _float_or_none(value) -> float | None:
            if value is None:
                return None
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        return BrokerOrderAuditSnapshot(
            order_id=str(getattr(order, "id", order_id)),
            status=(
                str(_enum_value(getattr(order, "status", None)))
                if getattr(order, "status", None) is not None
                else None
            ),
            stop_price=_float_or_none(getattr(order, "stop_price", None)),
            qty=_float_or_none(getattr(order, "qty", None)),
            time_in_force=(
                str(_enum_value(getattr(order, "time_in_force", None)))
                if getattr(order, "time_in_force", None) is not None
                else None
            ),
            submitted_at=self._parse_datetime(
                getattr(order, "submitted_at", None)
            ),
            updated_at=self._parse_datetime(getattr(order, "updated_at", None)),
            replaced_at=self._parse_datetime(
                getattr(order, "replaced_at", None)
            ),
            filled_at=self._parse_datetime(getattr(order, "filled_at", None)),
            filled_avg_price=_float_or_none(
                getattr(order, "filled_avg_price", None)
            ),
            replaces_order_id=(
                str(getattr(order, "replaces"))
                if getattr(order, "replaces", None)
                else None
            ),
            raw_json=json.dumps(raw_data, sort_keys=True, default=str),
            fetch_started_at=started_at,
            fetch_ended_at=ended_at,
            latency_ms=latency_ms,
        )

    def get_account(self, *, session_start_equity: float | None = None) -> AccountState:
        """
        Return the current account as Phase 6's `AccountState`. The optional
        `session_start_equity` is passed through to populate the daily-loss
        baseline; if omitted, it defaults to current equity (sensible only on
        the very first call of a session).
        """
        acct = self._with_retry(self._api.get_account, op_desc="get_account")
        equity = float(acct.equity)
        last_equity = float(acct.last_equity) if getattr(acct, "last_equity", None) is not None else None
        return AccountState(
            equity=equity,
            cash=float(acct.cash),
            session_start_equity=session_start_equity if session_start_equity is not None else equity,
            previous_close_equity=last_equity,
            open_positions=self.get_positions(),
        )

    def get_positions(self) -> dict[str, Position]:
        """Return all open positions keyed by symbol."""
        raw = self._with_retry(self._api.get_all_positions, op_desc="get_all_positions")
        out: dict[str, Position] = {}
        for p in raw:
            out[p.symbol] = Position(
                symbol=p.symbol,
                qty=float(p.qty),
                avg_entry_price=float(p.avg_entry_price),
                market_value=float(p.market_value),
                current_price=(
                    float(p.current_price)
                    if getattr(p, "current_price", None) is not None
                    else None
                ),
                cost_basis=(
                    float(p.cost_basis)
                    if getattr(p, "cost_basis", None) is not None
                    else None
                ),
                unrealized_pl=(
                    float(p.unrealized_pl)
                    if getattr(p, "unrealized_pl", None) is not None
                    else None
                ),
                unrealized_plpc=(
                    float(p.unrealized_plpc)
                    if getattr(p, "unrealized_plpc", None) is not None
                    else None
                ),
                qty_available=(
                    float(p.qty_available)
                    if getattr(p, "qty_available", None) is not None
                    else None
                ),
            )
        return out

    def get_intraday_equity_path(
        self,
        start: datetime,
        end: datetime,
    ) -> list[float]:
        """
        Account equity samples between `start` and `end`, oldest first.

        Backs the daily report's `Max intraday drawdown`. The engine's
        own per-cycle sampling only sees equity while the process is
        running and only every cycle interval; this is the broker's own
        1-minute series, so it covers the whole window including any
        stretch when the bot was down between `recycle_bot.sh` runs.

        `start`/`end` are passed explicitly rather than using Alpaca's
        `period="1D"`, which returns a rolling 24-hour window ending
        *now* — verified against the paper account on 2026-08-19, where
        it spanned 2026-08-18T17:17Z → 2026-08-19T17:17Z. That crosses
        UTC midnight and would fold part of yesterday into a figure the
        report labels as today's.

        `intraday_reporting="continuous"` includes pre/post-market and
        overnight. That is deliberate and matches how the engine samples:
        this bot holds positions overnight, so an extended-hours slide is
        a real drawdown, not noise to filter out.

        Returns `[]` on any failure — a degraded report field must never
        propagate an exception into the completed-session report scheduler.
        """
        request = GetPortfolioHistoryRequest(
            start=start,
            end=end,
            timeframe="1Min",
            intraday_reporting="continuous",
        )
        try:
            history = self._with_retry(
                lambda: self._api.get_portfolio_history(request),
                op_desc="get_portfolio_history",
            )
        except Exception as exc:
            logger.warning(
                f"portfolio history unavailable for "
                f"{start.isoformat()} → {end.isoformat()}: {exc}"
            )
            return []
        equity = getattr(history, "equity", None) or []
        return [float(value) for value in equity if value is not None]

    def get_open_orders(self) -> list[OpenOrder]:
        """All currently-open orders, projected into `OpenOrder`."""
        request = GetOrdersRequest(status=QueryOrderStatus.OPEN)
        raw = self._with_retry(
            lambda: self._api.get_orders(request),
            op_desc="get_orders(open)",
        )
        out: list[OpenOrder] = []
        for order in raw:
            projected = self._to_open_order(order)
            if projected is not None:
                out.append(projected)
        return out

    def sync_with_broker(
        self, *, session_start_equity: float | None = None
    ) -> BrokerSnapshot:
        """
        Authoritative snapshot of broker state. Phase 8's engine calls this
        at the top of every cycle and on startup before any decision.
        """
        return BrokerSnapshot(
            account=self.get_account(session_start_equity=session_start_equity),
            open_orders=self.get_open_orders(),
        )

    def get_closed_orders(
        self,
        *,
        after: datetime | None = None,
        until: datetime | None = None,
        symbols: list[str] | None = None,
        limit: int = 500,
    ) -> list[OrderResult]:
        """
        Retrieve filled / closed orders from Alpaca for reconciliation.

        Returns `OrderResult` objects so the caller gets the same typed
        interface as `place_order`. Filters to status=closed (terminal),
        optionally scoped by date range and symbols.
        """
        request = GetOrdersRequest(
            status=QueryOrderStatus.CLOSED,
            limit=limit,
            after=after,
            until=until,
        )

        raw = self._with_retry(
            lambda: self._api.get_orders(request),
            op_desc="get_orders(closed)",
        )

        results: list[OrderResult] = []
        for o in raw:
            info = self._to_closed_order_info(o)
            if info is None:
                continue
            if symbols and info.symbol not in symbols:
                continue
            results.append(OrderResult(
                status=info.status,
                order_id=info.order_id,
                symbol=info.symbol,
                requested_qty=info.qty,
                filled_qty=info.filled_qty,
                avg_fill_price=info.avg_fill_price,
                raw_status=info.raw_status,
                message=(
                    f"historical: {info.side.value} {info.qty} "
                    f"{info.symbol} @ {info.avg_fill_price}"
                ),
            ))
        return results

    def find_recent_filled_stop_order(
        self,
        *,
        symbol: str,
        after: datetime | None = None,
        until: datetime | None = None,
        limit: int = 500,
    ) -> ClosedOrderInfo | None:
        """
        Return the latest filled SELL stop order for ``symbol`` if one exists.

        Used as a recovery path when the websocket missed a protective-stop
        execution and the engine needs broker truth to reconstruct the exit.
        """
        request = GetOrdersRequest(
            status=QueryOrderStatus.CLOSED,
            limit=limit,
            after=after,
            until=until,
            symbols=[symbol],
        )
        raw = self._with_retry(
            lambda: self._api.get_orders(request),
            op_desc=f"get_orders(closed_stop:{symbol})",
        )

        candidates: list[ClosedOrderInfo] = []
        for order in raw:
            info = self._to_closed_order_info(order)
            if info is None:
                continue
            if info.symbol != symbol:
                continue
            if info.side is not Side.SELL:
                continue
            if info.order_type != "stop":
                continue
            if info.status is not OrderStatus.FILLED:
                continue
            candidates.append(info)

        if not candidates:
            return None

        candidates.sort(
            key=lambda item: item.filled_at or item.submitted_at or datetime.min.replace(tzinfo=timezone.utc)
        )
        return candidates[-1]

    def find_recent_filled_entry_order(
        self,
        *,
        symbol: str,
        after: datetime | None = None,
        until: datetime | None = None,
        limit: int = 500,
    ) -> ClosedOrderInfo | None:
        """
        Return the latest filled BUY entry order for ``symbol`` if one exists.

        Used by recovery paths that reconstruct a missing entry record from an
        already-open broker position and want the original broker ``filled_at``
        instead of the later recovery time.
        """
        request = GetOrdersRequest(
            status=QueryOrderStatus.CLOSED,
            limit=limit,
            after=after,
            until=until,
            symbols=[symbol],
        )
        raw = self._with_retry(
            lambda: self._api.get_orders(request),
            op_desc=f"get_orders(closed_entry:{symbol})",
        )

        candidates: list[ClosedOrderInfo] = []
        for order in raw:
            info = self._to_closed_order_info(order)
            if info is None:
                continue
            if info.symbol != symbol:
                continue
            if info.side is not Side.BUY:
                continue
            if info.status is not OrderStatus.FILLED:
                continue
            candidates.append(info)

        if not candidates:
            return None

        candidates.sort(
            key=lambda item: item.filled_at
            or item.submitted_at
            or datetime.min.replace(tzinfo=timezone.utc)
        )
        return candidates[-1]

    def find_recent_filled_sell_orders(
        self,
        *,
        symbol: str,
        after: datetime,
        until: datetime | None = None,
        limit: int = 500,
    ) -> list[ClosedOrderInfo]:
        """
        Return filled SELL orders for ``symbol`` after the current entry.

        This is the broker-history safety net for vanished positions whose
        close fill was missed by both synchronous confirmation and streaming.
        Results are chronological so callers can reconstruct multiple partial
        exits without relying on "latest order wins".
        """
        request = GetOrdersRequest(
            status=QueryOrderStatus.CLOSED,
            limit=limit,
            after=after,
            until=until,
            symbols=[symbol],
            side=AlpacaOrderSide.SELL,
        )
        raw = self._with_retry(
            lambda: self._api.get_orders(request),
            op_desc=f"get_orders(closed_sell:{symbol})",
        )

        candidates: list[ClosedOrderInfo] = []
        for order in raw:
            info = self._to_closed_order_info(order)
            if info is None:
                continue
            if info.symbol != symbol or info.side is not Side.SELL:
                continue
            if info.status is not OrderStatus.FILLED:
                continue
            if info.filled_qty <= 0 or info.avg_fill_price is None:
                continue
            candidates.append(info)

        candidates.sort(
            key=lambda item: item.filled_at
            or item.submitted_at
            or datetime.min.replace(tzinfo=timezone.utc)
        )
        return candidates

    # ── Write-side: place / cancel / close ───────────────────────────────

    def place_order(
        self,
        decision: RiskDecision,
        *,
        poll_timeout: float | None = None,
        poll_interval: float = 1.0,
        slippage_benchmark_price: float | None = None,
        slippage_benchmark_kind: str | None = None,
        slippage_benchmark_timestamp: str | None = None,
        slippage_measurement_quality: str | None = None,
    ) -> OrderResult:
        """
        Submit `decision` to Alpaca.

        Whole-share path (FRACTIONAL_ENABLED=False, or qty is a whole number):
          OTO GTC — entry + stop submitted atomically. Exact original behaviour.

        Fractional path (FRACTIONAL_ENABLED=True and qty has a decimal part):
          DAY market entry (Alpaca fractional requires DAY TIF, no OTO).
          After fill: standalone GTC stop for floor(qty) whole shares.
          The fractional remainder exits via engine exit signals.

        Refuses any non-`RiskDecision` input. There is no other way to call
        this — that is the Phase 6 / 7 contract.

        PR #60 commit 9 fix E (review finding): the four
        ``slippage_benchmark_*`` kwargs let the engine pass the arrival
        midpoint / latest-close / etc. it captured immediately before
        ``place_order`` so the substrate row records the exact
        provenance §10.5 of the discovery doc requires foundation to
        preserve. Without these, recovered fills lose the original
        benchmark and the new slippage taxonomy reads 'unavailable'.
        Callers that don't have provenance available leave them None;
        the substrate row records NULL and apply_order_event will
        eventually populate them via stream payload if available.
        """
        if not isinstance(decision, RiskDecision):
            raise TypeError(
                f"place_order requires a RiskDecision (got {type(decision).__name__}). "
                "Strategy signals must go through RiskManager.evaluate first."
            )
        # PLAN 11.47 R1 P1-2: resolve the order-type-dependent timeout default.
        # STOP_LIMIT entries rest at the broker (unfilled is the expected state
        # at submit time), so polling for 240s would stall the serial symbol
        # loop on every Donchian submission. The substrate's WS / cycle / startup
        # drains capture the eventual fill regardless. Explicit caller values
        # (most existing tests) bypass this and use whatever they passed.
        if poll_timeout is None:
            poll_timeout = (
                RESTING_ENTRY_CONFIRM_TIMEOUT_SECONDS
                if decision.order_type is OrderType.STOP_LIMIT
                else ORDER_CONFIRM_TIMEOUT_SECONDS
            )
        if not self._entries_allowed():
            logger.warning(
                f"entry blocked before broker dispatch: {decision.symbol} "
                "(global risk halt active)"
            )
            return self._entry_halt_result(decision.symbol, decision.qty)

        # Options path must come first — OCC symbols require the background
        # worker regardless of qty, and must never fall into the fractional path.
        import re
        is_option = bool(re.match(r"^[A-Z]{1,6}[0-9]{6}[CP][0-9]{8}$", decision.symbol))
        if is_option and decision.order_type is OrderType.LIMIT:
            if self._dry_run:
                logger.warning(
                    f"DRY RUN — option order NOT dispatched: "
                    f"{decision.qty} {decision.symbol}"
                )
                return OrderResult(
                    status=OrderStatus.FILLED,
                    order_id=f"dry-run-{uuid.uuid4().hex[:10]}",
                    symbol=decision.symbol,
                    requested_qty=decision.qty,
                    filled_qty=decision.qty,
                    avg_fill_price=decision.entry_reference_price,
                    raw_status="dry_run",
                    message="dry run — no option order dispatched",
                )

            opt_worker_id = f"opt-worker-{uuid.uuid4().hex[:10]}"
            client_order_id = f"opt-{decision.strategy_name}-{uuid.uuid4().hex[:8]}"
            position_uid = self._lifecycle_begin(
                decision=decision,
                client_order_id=client_order_id,
            )
            if position_uid is None:
                # The engine tracks this position by its uid from dispatch
                # to the drained terminal outcome. Without one it cannot
                # roll back a canceled entry or re-bind a fill, so refuse
                # before any broker submission.
                logger.error(
                    f"{decision.symbol} ({decision.strategy_name}): option "
                    "entry refused before submission — no durable lifecycle "
                    "identity (store unavailable or create_pending failed)"
                )
                return OrderResult(
                    status=OrderStatus.REJECTED,
                    order_id=None,
                    symbol=decision.symbol,
                    requested_qty=decision.qty,
                    filled_qty=0,
                    avg_fill_price=None,
                    raw_status="lifecycle_unavailable",
                    message=(
                        "option entry refused: durable lifecycle identity "
                        "unavailable"
                    ),
                )
            # Options enter with a simple DAY LIMIT, then the engine installs
            # and ratchets their required standalone GTC broker stop.
            self._lifecycle_orders_insert_pending(
                position_uid=position_uid,
                role="entry_primary",
                client_order_id=client_order_id,
                decision=decision,
                order_class="simple",
                time_in_force="day",
                intended_limit_price=(
                    float(decision.limit_price)
                    if decision.limit_price is not None
                    else None
                ),
                intended_stop_price=float(decision.stop_price),
                slippage_benchmark_price=slippage_benchmark_price,
                slippage_benchmark_kind=slippage_benchmark_kind,
                slippage_benchmark_timestamp=slippage_benchmark_timestamp,
                slippage_measurement_quality=slippage_measurement_quality,
            )

            dec = decision  # capture for closure

            def _on_submitted(cli_id: str, broker_order_id: str) -> None:
                """Fires once, synchronously, right after the worker's
                successful submit_order — never on pre-submit
                rejection. PR #60 commit 9 fix C: attach the broker
                order_id to the substrate row at the earliest possible
                moment so a worker crash between submit and first fill
                doesn't strand the row at order_id=NULL.

                Round 2 fix (finding 2): fires from the worker daemon
                thread; cannot touch the shared sqlite3 connection
                directly (check_same_thread=True). Enqueue for the
                engine cycle thread to drain via
                drain_lifecycle_attaches()."""
                with self._pending_lifecycle_attaches_lock:
                    self._pending_lifecycle_attaches.append(
                        (cli_id, broker_order_id, None)
                    )

            def _on_fill(status: str, filled_qty: float, avg_price: "float | None", order_id: str) -> None:
                # Per fix C: substrate attach now happens in
                # _on_submitted above. _on_fill no longer attaches;
                # for rejected status the worker passed
                # client_order_id as order_id (legacy contract) — that
                # value is intentionally NOT used to identify the
                # substrate row.
                result = OrderResult(
                    status={
                        "filled": OrderStatus.FILLED,
                        "partially_filled": OrderStatus.PARTIAL,
                    }.get(status, OrderStatus.CANCELED),
                    order_id=order_id,
                    symbol=dec.symbol,
                    requested_qty=dec.qty,
                    filled_qty=filled_qty,
                    avg_fill_price=avg_price,
                    raw_status=status,
                    message=f"options async fill: {status}",
                )
                with self._pending_option_lock:
                    self._pending_option_fills.append(
                        (dec, status, filled_qty, avg_price, order_id, position_uid)
                    )

            worker = OptionsExecutionWorker(
                decision=decision,
                api=self._api,
                stream_manager=self._stream_manager,
                on_fill=_on_fill,
                on_submitted=_on_submitted,
                client_order_id=client_order_id,
                entry_allowed=self._entry_allowed,
            )
            worker.start()

            return OrderResult(
                status=OrderStatus.ACCEPTED,
                order_id=opt_worker_id,
                symbol=decision.symbol,
                requested_qty=decision.qty,
                filled_qty=0.0,
                avg_fill_price=0.0,
                raw_status="accepted",
                message="dispatched to OptionsExecutionWorker",
                # The engine pre-registers ownership under this uid, and the
                # drained terminal outcome carries the same uid: a fill keeps
                # the registration, a cancel/reject rolls it back by uid.
                position_uid=position_uid,
            )

        if decision.protection_model is ProtectionModel.SIGNAL_EXIT_ONLY:
            if decision.order_type is not OrderType.MARKET:
                raise ValueError(
                    "SIGNAL_EXIT_ONLY broker entry supports MARKET entries "
                    "only in V1"
                )
            if decision.entry_max_price is not None:
                raise ValueError(
                    "SIGNAL_EXIT_ONLY broker entry does not support "
                    "entry_max_price in V1"
                )
            return self._place_fractional_order(
                decision,
                poll_timeout=poll_timeout,
                poll_interval=poll_interval,
                slippage_benchmark_price=slippage_benchmark_price,
                slippage_benchmark_kind=slippage_benchmark_kind,
                slippage_benchmark_timestamp=slippage_benchmark_timestamp,
                slippage_measurement_quality=slippage_measurement_quality,
            )

        # PLAN 11.32: when an entry price cap is in effect, force the
        # whole-share path so the capped DAY LIMIT + OTO branch applies.
        # Alpaca's fractional path is market-only and cannot enforce a
        # limit, so a fractional capped entry would otherwise silently
        # bypass the guard — the exact class of bug that triggered this
        # work (QCOM 2026-05-11 was fractional). Flooring loses at most
        # 1 share of sizing precision (always conservative — never
        # exceeds the original risk budget) and is acceptable for the
        # equity-trend strategies that use caps.
        if (
            decision.entry_max_price is not None
            and math.floor(decision.qty) != decision.qty
        ):
            floored = math.floor(decision.qty)
            if floored < 1:
                logger.warning(
                    f"[entry-guard] {decision.symbol}: capped entry rounds "
                    f"down to 0 whole shares (qty={decision.qty}, "
                    f"cap=${decision.entry_max_price:.2f}); rejecting — a "
                    f"sub-share fractional fill cannot be price-capped on Alpaca"
                )
                return OrderResult(
                    status=OrderStatus.REJECTED,
                    order_id=None,
                    symbol=decision.symbol,
                    requested_qty=decision.qty,
                    filled_qty=0,
                    avg_fill_price=None,
                    raw_status=None,
                    message=(
                        f"capped entry rounds to 0 whole shares "
                        f"(qty={decision.qty}, cap=${decision.entry_max_price:.2f})"
                    ),
                )
            logger.info(
                f"[entry-guard] {decision.symbol}: flooring fractional qty "
                f"{decision.qty} -> {floored} so the entry_max_price cap "
                f"can be enforced via DAY LIMIT + OTO"
            )
            decision = replace(decision, qty=float(floored))

        # Route fractional quantities to the DAY-entry + GTC-stop path.
        # When FRACTIONAL_ENABLED=False, _size_position always returns a whole
        # number so math.floor(qty) == qty is always True — this branch is
        # never entered and the OTO path below is byte-for-byte unchanged.
        if math.floor(decision.qty) != decision.qty:
            return self._place_fractional_order(
                decision, poll_timeout=poll_timeout, poll_interval=poll_interval,
                slippage_benchmark_price=slippage_benchmark_price,
                slippage_benchmark_kind=slippage_benchmark_kind,
                slippage_benchmark_timestamp=slippage_benchmark_timestamp,
                slippage_measurement_quality=slippage_measurement_quality,
            )

        # Build request object.
        client_order_id = f"{decision.strategy_name}-{uuid.uuid4().hex[:10]}"
        # Operator Controls Phase A — position_uid is created later,
        # AFTER the dry-run guard. Creating it before would persist a
        # pending lifecycle row that no broker order ever backs (a
        # preflight dry run would leak rows that look like real
        # positions to the operator CLI).
        position_uid: str | None = None
        if decision.stop_price is None:
            raise ValueError("BROKER_STOP decision is missing stop_price")
        stop_loss = StopLossRequest(stop_price=round(decision.stop_price, 2))
        # PLAN 11.53: the OTO child is attached BEFORE the fill, so it can
        # only carry the reference-derived level. Record that as what was
        # actually placed; the capped-entry branch below overwrites it if
        # (and only if) it successfully rebuilds the stop post-fill.
        placed_stop: float | None = float(stop_loss.stop_price)

        tif = TimeInForce.DAY if self._time_in_force == "day" else TimeInForce.GTC

        # PLAN 11.32: an entry price cap on a MARKET decision is submitted as a
        # marketable DAY LIMIT + OTO at the cap. DAY (never GTC) so an unfilled
        # capped entry expires at session close instead of ghost-filling later.
        if (
            decision.order_type is OrderType.MARKET
            and decision.entry_max_price is not None
        ):
            cap = round(decision.entry_max_price, 2)
            logger.info(
                f"[entry-guard] {decision.symbol}: market entry capped at "
                f"${cap:.2f} (ref ${decision.entry_reference_price:.2f}); "
                f"submitting as DAY LIMIT + OTO"
            )
            order_request = LimitOrderRequest(
                symbol=decision.symbol,
                qty=decision.qty,
                side=AlpacaOrderSide.BUY if decision.side is Side.BUY else AlpacaOrderSide.SELL,
                type=AlpacaOrderType.LIMIT,
                time_in_force=TimeInForce.DAY,
                order_class=AlpacaOrderClass.OTO,
                stop_loss=stop_loss,
                client_order_id=client_order_id,
                limit_price=cap,
            )
        elif decision.order_type is OrderType.LIMIT:
            if decision.limit_price is None:
                raise ValueError("LIMIT decision missing limit_price")
            order_request = LimitOrderRequest(
                symbol=decision.symbol,
                qty=decision.qty,
                side=AlpacaOrderSide.BUY if decision.side is Side.BUY else AlpacaOrderSide.SELL,
                type=AlpacaOrderType.LIMIT,
                time_in_force=tif,
                order_class=AlpacaOrderClass.OTO,
                stop_loss=stop_loss,
                client_order_id=client_order_id,
                limit_price=round(decision.limit_price, 2),
            )
        elif decision.order_type is OrderType.STOP_LIMIT:
            # PLAN 11.47: Donchian breakout entries rest at the broker as a
            # DAY stop-limit. The stop arms when price trades through the
            # prior-N-day high (`entry_trigger_price`); the limit prevents
            # chase past `limit_price`. DAY TIF (never GTC) so an unfilled
            # arming order expires at session close instead of ghost-filling
            # the next session at a stale level. OTO carries the protective
            # ATR stop, recorded by the substrate via P-4 dispatch as a
            # `protective_stop` row.
            if decision.entry_trigger_price is None or decision.limit_price is None:
                raise ValueError(
                    "STOP_LIMIT decision missing entry_trigger_price or limit_price"
                )
            trigger = round(decision.entry_trigger_price, 2)
            cap = round(decision.limit_price, 2)
            logger.info(
                f"[entry-guard] {decision.symbol}: STOP_LIMIT trigger=${trigger:.2f}, "
                f"limit=${cap:.2f} (ref ${decision.entry_reference_price:.2f}, "
                f"stop ${decision.stop_price:.2f}); submitting as DAY STOP_LIMIT + OTO"
            )
            order_request = StopLimitOrderRequest(
                symbol=decision.symbol,
                qty=decision.qty,
                side=AlpacaOrderSide.BUY if decision.side is Side.BUY else AlpacaOrderSide.SELL,
                type=AlpacaOrderType.STOP_LIMIT,
                time_in_force=TimeInForce.DAY,
                order_class=AlpacaOrderClass.OTO,
                stop_loss=stop_loss,
                client_order_id=client_order_id,
                stop_price=trigger,
                limit_price=cap,
            )
        else:
            order_request = MarketOrderRequest(
                symbol=decision.symbol,
                qty=decision.qty,
                side=AlpacaOrderSide.BUY if decision.side is Side.BUY else AlpacaOrderSide.SELL,
                type=AlpacaOrderType.MARKET,
                time_in_force=tif,
                order_class=AlpacaOrderClass.OTO,
                stop_loss=stop_loss,
                client_order_id=client_order_id,
            )

        logger.info(
            f"placing {decision.order_type.value} {decision.side.value} "
            f"{decision.qty} {decision.symbol} (stop ${decision.stop_price:.2f}, "
            f"client_id={client_order_id})"
        )

        if self._dry_run:
            logger.warning(
                f"DRY RUN — order NOT submitted: {decision.order_type.value} "
                f"{decision.side.value} {decision.qty} {decision.symbol}"
            )
            return OrderResult(
                status=OrderStatus.FILLED,
                order_id=f"dry-run-{uuid.uuid4().hex[:10]}",
                symbol=decision.symbol,
                requested_qty=decision.qty,
                filled_qty=decision.qty,
                avg_fill_price=decision.entry_reference_price,
                raw_status="dry_run",
                message="dry run — no order submitted",
            )

        # Operator Controls Phase A — write the pending lifecycle row
        # only after the dry-run guard passes, so a preflight dry run
        # never leaks pending positions to the operator CLI.
        position_uid = self._lifecycle_begin(
            decision=decision,
            client_order_id=client_order_id,
        )
        if self._lifecycle_store is not None and position_uid is None:
            return self._reject_missing_lifecycle_identity(decision)
        # Foundation commit 6 — same dry-run discipline for the per-order
        # substrate: only insert AFTER the dry-run guard. order_class on
        # every equity entry branch above is OTO (stop_loss is always
        # attached). time_in_force is the resolved Alpaca TIF on the
        # request just built.
        self._lifecycle_orders_insert_pending(
            position_uid=position_uid,
            role="entry_primary",
            client_order_id=client_order_id,
            decision=decision,
            order_class="oto",
            time_in_force=str(order_request.time_in_force.value),
            intended_stop_price=float(decision.stop_price),
            # PLAN 11.47 R1 P1-1: STOP_LIMIT entries persist the broker stop
            # arming level (decision.entry_trigger_price). The substrate-
            # recovery path in the engine reads this back to reconstruct a
            # valid STOP_LIMIT RiskDecision (which __post_init__ requires
            # both trigger and limit, else raises). Other order types pass
            # None — only StopLimit* requests have a distinct stop_price
            # *and* limit_price; for OTO MARKET/LIMIT the stop_loss leg
            # carries the protective stop and there is no entry trigger.
            intended_trigger_price=(
                float(decision.entry_trigger_price)
                if decision.entry_trigger_price is not None
                else None
            ),
            intended_limit_price=(
                float(order_request.limit_price)
                if getattr(order_request, "limit_price", None) is not None
                else None
            ),
            slippage_benchmark_price=slippage_benchmark_price,
            slippage_benchmark_kind=slippage_benchmark_kind,
            slippage_benchmark_timestamp=slippage_benchmark_timestamp,
            slippage_measurement_quality=slippage_measurement_quality,
        )

        # Register with the stream before submitting to avoid a fill-before-watch race.
        stream_event: threading.Event | None = None
        if self._stream_manager is not None:
            stream_event = self._stream_manager.watch(client_order_id)

        if not self._entries_allowed():
            logger.warning(
                f"entry canceled before Alpaca submit: {decision.symbol} "
                "(global risk halt active)"
            )
            if self._stream_manager is not None:
                self._stream_manager.unwatch(client_order_id)
            self._lifecycle_mark_canceled(position_uid)
            return self._entry_halt_result(decision.symbol, decision.qty)

        try:
            order = self._with_retry(
                lambda: self._api.submit_order(order_request),
                op_desc=f"submit_order({decision.symbol})",
                retry_safe=False,
            )
        except (
            APIError,
            RequestsConnectionError,
            RequestsTimeout,
            ConnectionError,
            TimeoutError,
        ) as e:
            if is_ambiguous_write_error(e):
                if self._stream_manager is not None:
                    self._stream_manager.unwatch(client_order_id)
                return self._unknown_at_submit(
                    client_order_id=client_order_id,
                    symbol=decision.symbol,
                    requested_qty=decision.qty,
                    error=e,
                    position_uid=position_uid,
                )
            if self._stream_manager is not None:
                self._stream_manager.unwatch(client_order_id)
            logger.error(f"broker rejected {decision.symbol}: {e}")
            # Lifecycle: zero-fill rejection — mark canceled so the row
            # doesn't sit indefinitely as 'pending'.
            self._lifecycle_mark_canceled(position_uid)
            return OrderResult(
                status=OrderStatus.REJECTED,
                order_id=None,
                symbol=decision.symbol,
                requested_qty=decision.qty,
                filled_qty=0,
                avg_fill_price=None,
                raw_status=None,
                message=str(e),
                position_uid=position_uid,
            )

        order_id = str(order.id)
        attached_stop_leg_id = self._find_stop_leg_id(order)

        # Foundation commit 6 — populate the substrate row's broker-assigned
        # order_id immediately on submit return so the WebSocket / cycle
        # reconciliation paths can advance it via apply_order_event.
        self._lifecycle_orders_attach_order_id(
            client_order_id=client_order_id,
            order_id=order_id,
        )

        # P-4: insert a `protective_stop` row for the OTO child the
        # broker just created. Every equity entry branch in place_order
        # is OTO, so the parent order always has a stop_loss leg with
        # its own broker-assigned ids. The substrate stays consistent
        # with the legacy `_find_stop_leg_id` extraction above (which
        # only fires for capped entries) — we extract for ALL bracket
        # entries here.
        stop_leg_details = self._find_stop_leg_details(order)
        if stop_leg_details is not None:
            stop_oid, stop_cli = stop_leg_details
            entry_tif = (
                order_request.time_in_force.value
                if hasattr(order_request.time_in_force, "value")
                else str(order_request.time_in_force)
            )
            self._lifecycle_orders_record_protective_stop(
                position_uid=position_uid,
                client_order_id=stop_cli,
                broker_order_id=stop_oid,
                stop_price=float(decision.stop_price),
                qty=float(decision.qty),
                parent_order_id=order_id,
                order_class="oto",
                time_in_force=entry_tif,
            )

        # Bind the real Alpaca order ID back to the pre-submit watch so either
        # identifier can resolve the same terminal update.
        if self._stream_manager is not None:
            self._stream_manager.bind_submitted_order(
                client_order_id=client_order_id,
                order_id=order_id,
                stop_leg_ids=[
                    str(leg.id)
                    for leg in (getattr(order, "legs", None) or [])
                    if getattr(leg, "id", None) is not None
                ],
            )

        try:
            result = self._wait_for_fill(
                order_id=order_id,
                symbol=decision.symbol,
                requested_qty=decision.qty,
                timeout=poll_timeout,
                interval=poll_interval,
                stream_event=stream_event,
            )
        except Exception as e:
            result = self._unknown_after_submit(
                order_id=order_id,
                symbol=decision.symbol,
                requested_qty=decision.qty,
                error=e,
            )
        if (
            (
                decision.entry_max_price is not None
                or decision.stop_anchor.value == "fill"
            )
            and result.status is OrderStatus.FILLED
        ):
            try:
                # Alpaca-verified 2026-07-09: OTO child stops cannot be
                # promoted in-place by changing time_in_force. Rebuild the
                # durable protection as a standalone GTC stop after the DAY
                # child is live and the entry fill is confirmed.
                # PLAN 11.53: this rebuild already happens after the fill
                # is confirmed, so re-anchor to the real entry while we
                # are replacing the order anyway.
                rebuilt_stop = decision.stop_for_fill(result.avg_fill_price)
                needs_durable_rebuild = decision.entry_max_price is not None
                needs_price_reanchor = (
                    abs(float(rebuilt_stop) - float(decision.stop_price)) >= 0.005
                )
                if needs_durable_rebuild or needs_price_reanchor:
                    if attached_stop_leg_id is None:
                        parent = self._with_retry(
                            lambda: self._api.get_order_by_id(
                                order_id,
                                GetOrderByIdRequest(nested=True),
                            ),
                            op_desc=f"get_nested_order({order_id})",
                        )
                        attached_stop_leg_id = self._find_stop_leg_id(parent)
                    rebuilt = self.replace_protective_stop_with_standalone_gtc(
                        symbol=decision.symbol,
                        stop_order_id=attached_stop_leg_id,
                        qty=result.filled_qty,
                        stop_price=rebuilt_stop,
                        fallback_stop_price=float(decision.stop_price),
                        client_order_id_prefix="equity-stop-gtc",
                        position_uid=position_uid,
                    )
                    # Report the stop that actually survived: either the target
                    # or the restored fallback returned by the helper.
                    placed_stop = float(rebuilt.stop_price)
            except Exception as exc:
                # The entry is already filled. Preserve the truthful fill result
                # and let engine reconciliation retry durable-stop rebuild.
                # The attached child may already have been canceled before both
                # target and fallback submissions failed, so do not report the
                # old level as live.
                placed_stop = None
                logger.error(
                    f"{decision.symbol}: filled entry but attached stop GTC "
                    f"rebuild failed: {exc}"
                )
        # Lifecycle: best-effort fill transition. Returns the result
        # with position_uid attached so the engine can pass it to
        # TradeLogger.log().
        self._lifecycle_mark_filled(position_uid=position_uid, result=result)
        return replace(
            result, position_uid=position_uid, placed_stop_price=placed_stop,
            stop_placement_reported=True,
        )

    def _place_fractional_order(
        self,
        decision: RiskDecision,
        *,
        poll_timeout: float,
        poll_interval: float,
        slippage_benchmark_price: float | None = None,
        slippage_benchmark_kind: str | None = None,
        slippage_benchmark_timestamp: str | None = None,
        slippage_measurement_quality: str | None = None,
    ) -> OrderResult:
        """
        Simple DAY market entry path.

        This handles fractional stopped equities and every signal-exit-only
        equity (whole or fractional). Alpaca fractional shares cannot use OTO,
        and signal-exit-only decisions intentionally have no stop child, so
        both contracts share the same simple entry submission:
          1. DAY MarketOrderRequest (fractional qty, no stop leg).
          2. For BROKER_STOP only, after confirmed fill: GTC StopOrderRequest
             for floor(qty) whole shares.

        If floor(qty) == 0 (qty < 1 share), no stop can be submitted — the
        position exits via engine exit signals only (logged as WARNING).

        If stop submission fails after a successful fill, an ERROR is logged.
        The position is unprotected until the engine's next exit signal; close
        manually if that occurs.

        When FRACTIONAL_ENABLED=False this method is never called — place_order()
        routes directly to the OTO GTC path, which is byte-for-byte unchanged.
        """
        client_order_id = f"{decision.strategy_name}-frac-{uuid.uuid4().hex[:10]}"
        # Operator Controls Phase A — position_uid created after the
        # dry-run guard below; same reasoning as in place_order().
        position_uid: str | None = None

        signal_exit_only = (
            decision.protection_model is ProtectionModel.SIGNAL_EXIT_ONLY
        )
        if signal_exit_only and decision.order_type is not OrderType.MARKET:
            raise ValueError(
                "SIGNAL_EXIT_ONLY simple entry supports MARKET entries only "
                "in V1"
            )
        if signal_exit_only and decision.entry_max_price is not None:
            raise ValueError(
                "SIGNAL_EXIT_ONLY simple entry does not support "
                "entry_max_price in V1"
            )
        # PLAN 11.32: defense in depth for stopped fractional decisions.
        # place_order() floors capped quantities into the whole-share capped
        # LIMIT+OTO path. Reaching this helper with a cap is therefore a
        # caller bug and must fail before any lifecycle or broker side effect.
        if decision.entry_max_price is not None:
            raise ValueError(
                f"entry_max_price ${decision.entry_max_price:.2f} reached "
                "the fractional simple-order path"
            )
        protection_text = (
            "signal-exit protection"
            if signal_exit_only
            else f"stop ${decision.stop_price:.2f}"
        )
        logger.info(
            f"placing simple DAY market buy {decision.qty} {decision.symbol} "
            f"[{protection_text}, client_id={client_order_id}]"
        )

        if self._dry_run:
            logger.warning(
                f"DRY RUN — fractional order NOT submitted: "
                f"market buy {decision.qty} {decision.symbol}"
            )
            return OrderResult(
                status=OrderStatus.FILLED,
                order_id=f"dry-run-{uuid.uuid4().hex[:10]}",
                symbol=decision.symbol,
                requested_qty=decision.qty,
                filled_qty=decision.qty,
                avg_fill_price=decision.entry_reference_price,
                raw_status="dry_run",
                message="dry run — no order submitted",
                stop_placement_reported=True,
                protection_status=(
                    "not_required" if signal_exit_only else "failed"
                ),
            )

        # Operator Controls Phase A — pending lifecycle row written
        # only after the dry-run guard passes.
        position_uid = self._lifecycle_begin(
            decision=decision,
            client_order_id=client_order_id,
        )
        if self._lifecycle_store is not None and position_uid is None:
            return self._reject_missing_lifecycle_identity(decision)
        # Foundation commit 6 — fractional entries are 'simple' market
        # orders (no order_class / no attached stop_loss); the GTC stop
        # is submitted standalone after the fill below. Reflect that
        # truthfully in the substrate so apply_order_event's role-based
        # accounting doesn't expect a stop_loss leg here.
        self._lifecycle_orders_insert_pending(
            position_uid=position_uid,
            role="entry_primary",
            client_order_id=client_order_id,
            decision=decision,
            order_class="simple",
            time_in_force="day",
            intended_stop_price=(
                float(decision.stop_price)
                if decision.stop_price is not None else None
            ),
            slippage_benchmark_price=slippage_benchmark_price,
            slippage_benchmark_kind=slippage_benchmark_kind,
            slippage_benchmark_timestamp=slippage_benchmark_timestamp,
            slippage_measurement_quality=slippage_measurement_quality,
        )

        order_request = MarketOrderRequest(
            symbol=decision.symbol,
            qty=decision.qty,
            side=AlpacaOrderSide.BUY if decision.side is Side.BUY else AlpacaOrderSide.SELL,
            type=AlpacaOrderType.MARKET,
            time_in_force=TimeInForce.DAY,   # required for fractional
            client_order_id=client_order_id,
            # No order_class / stop_loss — stop submitted separately after fill.
        )

        # Register with stream before submitting to avoid fill-before-watch race.
        stream_event: threading.Event | None = None
        if self._stream_manager is not None:
            stream_event = self._stream_manager.watch(client_order_id)

        if not self._entries_allowed():
            logger.warning(
                f"fractional entry canceled before Alpaca submit: "
                f"{decision.symbol} (global risk halt active)"
            )
            if self._stream_manager is not None:
                self._stream_manager.unwatch(client_order_id)
            self._lifecycle_mark_canceled(position_uid)
            return self._entry_halt_result(decision.symbol, decision.qty)

        try:
            order = self._with_retry(
                lambda: self._api.submit_order(order_request),
                op_desc=f"submit_frac_order({decision.symbol})",
                retry_safe=False,
            )
        except (
            APIError,
            RequestsConnectionError,
            RequestsTimeout,
            ConnectionError,
            TimeoutError,
        ) as e:
            if is_ambiguous_write_error(e):
                if self._stream_manager is not None:
                    self._stream_manager.unwatch(client_order_id)
                return self._unknown_at_submit(
                    client_order_id=client_order_id,
                    symbol=decision.symbol,
                    requested_qty=decision.qty,
                    error=e,
                    position_uid=position_uid,
                )
            if self._stream_manager is not None:
                self._stream_manager.unwatch(client_order_id)
            logger.error(f"broker rejected fractional {decision.symbol}: {e}")
            self._lifecycle_mark_canceled(position_uid)
            return OrderResult(
                status=OrderStatus.REJECTED,
                order_id=None,
                symbol=decision.symbol,
                requested_qty=decision.qty,
                filled_qty=0,
                avg_fill_price=None,
                raw_status=None,
                message=str(e),
                position_uid=position_uid,
            )

        order_id = str(order.id)
        # Foundation commit 6 — attach broker-assigned order_id on the
        # per-order substrate row before the stream binding so subsequent
        # apply_order_event calls can resolve by order_id.
        self._lifecycle_orders_attach_order_id(
            client_order_id=client_order_id,
            order_id=order_id,
        )
        if self._stream_manager is not None:
            self._stream_manager.bind_submitted_order(
                client_order_id=client_order_id,
                order_id=order_id,
            )

        try:
            result = self._wait_for_fill(
                order_id=order_id,
                symbol=decision.symbol,
                requested_qty=decision.qty,
                timeout=poll_timeout,
                interval=poll_interval,
                stream_event=stream_event,
            )
        except Exception as e:
            result = self._unknown_after_submit(
                order_id=order_id,
                symbol=decision.symbol,
                requested_qty=decision.qty,
                error=e,
            )
            self._lifecycle_mark_filled(position_uid=position_uid, result=result)
            return replace(result, position_uid=position_uid)

        # Submit standalone GTC stop for the whole-share portion after fill.
        # Alpaca stop orders require whole shares; fractional remainder exits
        # via engine exit signals when the strategy fires.
        #
        # PLAN 11.53: stays None unless a stop is actually accepted — an
        # unprotected fractional entry must not report a stop the trade
        # log would then record as existing.
        placed_stop: float | None = None
        if result.status is OrderStatus.FILLED and not signal_exit_only:
            if decision.stop_price is None:
                raise ValueError("BROKER_STOP decision is missing stop_price")
            stop_qty = math.floor(decision.qty)
            if stop_qty >= 1:
                # PLAN 11.53: anchor the stop to the price we actually
                # filled at, not to the signal-bar close it was derived
                # from. This path already submits the stop *after* the
                # fill, so the correct anchor is simply available — no
                # cancel/replace and no drift threshold needed.
                anchored_stop = decision.stop_for_fill(result.avg_fill_price)
                if anchored_stop is None:
                    raise ValueError("BROKER_STOP decision produced no stop")
                if abs(anchored_stop - decision.stop_price) > 0.005:
                    logger.info(
                        f"{decision.symbol}: stop re-anchored to fill — "
                        f"${decision.stop_price:.2f} → ${anchored_stop:.2f} "
                        f"(ref ${decision.entry_reference_price:.2f}, "
                        f"fill ${result.avg_fill_price:.2f})"
                    )
                stop_client_id = f"frac-stop-{uuid.uuid4().hex[:10]}"
                stop_request = StopOrderRequest(
                    symbol=decision.symbol,
                    qty=stop_qty,
                    side=AlpacaOrderSide.SELL,
                    time_in_force=TimeInForce.GTC,
                    stop_price=round(anchored_stop, 2),
                    client_order_id=stop_client_id,
                )
                try:
                    stop_order = self._with_retry(
                        lambda: self._api.submit_order(stop_request),
                        op_desc=f"submit_frac_stop({decision.symbol})",
                        retry_safe=False,
                    )
                    self._register_standalone_stop_leg(stop_order)
                    # Broker accepted it — this is the stop that exists.
                    placed_stop = float(anchored_stop)
                    # P-4: protective_stop substrate row for the
                    # standalone GTC stop. order_class='simple' (no
                    # broker-attached parent — this stop is a
                    # separate submission after the fractional fill);
                    # parent_order_id ties it to the entry for
                    # observability and apply_order_event lookups.
                    self._lifecycle_orders_record_protective_stop(
                        position_uid=position_uid,
                        client_order_id=stop_client_id,
                        broker_order_id=str(stop_order.id),
                        stop_price=float(anchored_stop),
                        qty=float(stop_qty),
                        parent_order_id=order_id,
                        order_class="simple",
                    )
                    logger.info(
                        f"[fractional] GTC stop: sell {stop_qty} "
                        f"{decision.symbol} @ ${anchored_stop:.2f}"
                    )
                except APIError as e:
                    logger.error(
                        f"[fractional] stop submission failed for "
                        f"{decision.symbol}: {e} — position has no stop "
                        f"protection; close manually or wait for exit signal"
                    )
            else:
                logger.warning(
                    f"[fractional] {decision.symbol}: qty={decision.qty:.4f} — "
                    f"no whole-share stop possible (floor=0); "
                    f"position exits via engine signals only"
                )

        # Operator Controls Phase A — lifecycle transition on the
        # success path. Best-effort.
        self._lifecycle_mark_filled(position_uid=position_uid, result=result)
        return replace(
            result, position_uid=position_uid, placed_stop_price=placed_stop,
            stop_placement_reported=True,
            protection_status=(
                "not_required"
                if signal_exit_only
                else "placed" if placed_stop is not None else "failed"
            ),
        )

    def reconcile_submitted_order(
        self,
        *,
        order_id: str,
        symbol: str,
        requested_qty: float,
    ) -> OrderResult:
        """
        Reconcile a bot-submitted order whose post-submit confirmation failed.

        This is intentionally narrow: callers must provide the exact order_id
        returned by Alpaca. Unknown broker positions are not adopted through
        this path.
        """
        order = self._with_retry(
            lambda: self._api.get_order_by_id(order_id),
            op_desc=f"reconcile_order({order_id})",
        )
        raw = order.status.value if isinstance(order.status, AlpacaOrderStatus) else str(order.status)
        mapped = _ALPACA_TERMINAL.get(raw)
        if mapped is not None and mapped is not OrderStatus.PARTIAL:
            return self._build_result(order, symbol, requested_qty, mapped)

        filled = float(order.filled_qty or 0)
        if filled > 0:
            return self._build_result(order, symbol, requested_qty, OrderStatus.PARTIAL)

        return self._build_result(order, symbol, requested_qty, OrderStatus.PENDING)

    def drain_option_fills(self) -> list[tuple]:
        """
        Return and clear all option fill events reported by background workers.
        Each entry is (RiskDecision, status_str, filled_qty, avg_fill_price, order_id).
        TradingEngine drains this each cycle to log fills and update position ownership.
        """
        with self._pending_option_lock:
            fills = list(self._pending_option_fills)
            self._pending_option_fills.clear()
        return fills

    def drain_lifecycle_attaches(self) -> list[tuple[str, str, str | None]]:
        """Return and clear (client_order_id, broker_order_id,
        submitted_at) tuples enqueued from background worker threads.

        PR #60 round 2 fix (finding 2): the shared sqlite3 connection
        was opened on the main thread with check_same_thread=True.
        Worker threads (OptionsExecutionWorker, SpreadExecutionWorker)
        cannot call lifecycle_orders_store.attach_broker_order_id
        directly. The on_submitted callback enqueues here; the engine
        drains and applies on the connection-owning thread.

        Same drain pattern as drain_option_fills / drain_spread_fills.
        """
        with self._pending_lifecycle_attaches_lock:
            attaches = list(self._pending_lifecycle_attaches)
            self._pending_lifecycle_attaches.clear()
        return attaches

    def drain_lifecycle_close_attaches(
        self,
    ) -> list[tuple[str, str, str | None]]:
        """§10.7 fix-up — drain per-submit attach events from spread
        close workers. Same shape as drain_lifecycle_attaches but
        applied via `attach_or_update_order_id_for_walk_step` rather
        than the strict `attach_broker_order_id`, so walk-step
        overwrites are permitted while the row is non-terminal."""
        with self._pending_lifecycle_attaches_lock:
            attaches = list(self._pending_lifecycle_close_attaches)
            self._pending_lifecycle_close_attaches.clear()
        return attaches

    def place_spread_order(
        self,
        *,
        legs: list[SpreadLeg],
        qty: int,
        limit_price: float,
        strategy_name: str,
    ) -> OrderResult:
        """
        Submit an atomic multi-leg (MLEG) limit order synchronously (11.28).

        Low-level primitive: builds the combo request, submits it, and
        returns the broker's initial ``OrderResult``. It does **not** run a
        watch/cancel loop — the async lifecycle (stream watch + timeout
        cancel) is ``SpreadExecutionWorker``'s job. The integration verify
        script calls this directly; PR 3's credit-spread strategy will go
        through the worker.

        ``limit_price`` is the net price of the combo. Alpaca's MLEG sign
        convention: **positive** is a net debit paid, **negative** is a net
        credit required. A bull put credit spread collecting ~$1.40/share is
        submitted with ``limit_price = -1.40`` — a positive value would mean
        "pay any debit up to that amount" and fill near-instantly.

        ``OrderResult.symbol`` is the short (SELL) leg's OCC string — the
        spread's defining contract.
        """
        short_leg = next((leg for leg in legs if leg.side is Side.SELL), legs[0])
        rep_symbol = short_leg.occ_symbol

        if self._dry_run:
            logger.warning(
                f"DRY RUN — MLEG spread order NOT submitted: {qty}× "
                f"[{', '.join(leg.occ_symbol for leg in legs)}] @ net {limit_price:.2f}"
            )
            return OrderResult(
                status=OrderStatus.FILLED,
                order_id=f"dry-run-{uuid.uuid4().hex[:10]}",
                symbol=rep_symbol,
                requested_qty=qty,
                filled_qty=qty,
                avg_fill_price=round(limit_price, 2),
                raw_status="dry_run",
                message="dry run — no MLEG order submitted",
            )

        client_order_id = f"spr-{strategy_name}-{uuid.uuid4().hex[:10]}"
        try:
            req = build_mleg_request(
                legs=legs,
                qty=qty,
                limit_price=limit_price,
                client_order_id=client_order_id,
            )
        except ValueError as e:
            logger.error(f"place_spread_order: invalid MLEG request: {e}")
            return OrderResult(
                status=OrderStatus.REJECTED,
                order_id=None,
                symbol=rep_symbol,
                requested_qty=qty,
                filled_qty=0,
                avg_fill_price=None,
                raw_status=None,
                message=str(e),
            )

        try:
            order = self._with_retry(
                lambda: self._api.submit_order(req),
                op_desc=f"place_spread_order({rep_symbol})",
                retry_safe=False,
            )
        except (
            APIError,
            RequestsConnectionError,
            RequestsTimeout,
            ConnectionError,
            TimeoutError,
        ) as e:
            if is_ambiguous_write_error(e):
                return self._unknown_at_submit(
                    client_order_id=client_order_id,
                    symbol=rep_symbol,
                    requested_qty=qty,
                    error=e,
                )
            logger.error(f"place_spread_order({rep_symbol}) rejected: {e}")
            return OrderResult(
                status=OrderStatus.REJECTED,
                order_id=None,
                symbol=rep_symbol,
                requested_qty=qty,
                filled_qty=0,
                avg_fill_price=None,
                raw_status=None,
                message=str(e),
            )

        raw_status = (
            order.status.value
            if hasattr(order.status, "value")
            else str(order.status)
        )
        status = _ALPACA_TERMINAL.get(raw_status, OrderStatus.ACCEPTED)
        logger.info(
            f"MLEG spread order {order.id} submitted ({rep_symbol}) — "
            f"status={raw_status}"
        )
        return OrderResult(
            status=status,
            order_id=str(order.id),
            symbol=rep_symbol,
            requested_qty=qty,
            filled_qty=float(getattr(order, "filled_qty", 0) or 0),
            avg_fill_price=(
                float(order.filled_avg_price)
                if getattr(order, "filled_avg_price", None) is not None
                else None
            ),
            raw_status=raw_status,
            message="MLEG combo order submitted",
        )

    def close_spread_order(
        self,
        *,
        legs: list[SpreadLeg],
        qty: int,
        limit_price: float,
        strategy_name: str,
    ) -> OrderResult:
        """
        Submit a closing MLEG combo order for an open spread (11.28).

        Accepts the same ``legs`` used to open the spread and rebuilds them
        as the *reversing* trade: each leg's side is flipped and the intent
        becomes ``*_TO_CLOSE``. For a bull put credit spread opened as
        short SELL_TO_OPEN + long BUY_TO_OPEN, this produces short
        BUY_TO_CLOSE + long SELL_TO_CLOSE — the trade that actually flattens
        the position.

        ``limit_price`` is the net debit paid to buy the spread back
        (positive, per the Alpaca MLEG sign convention).
        """
        closing_legs = [
            SpreadLeg(
                occ_symbol=leg.occ_symbol,
                side=Side.BUY if leg.side is Side.SELL else Side.SELL,
                opening=False,
                ratio_qty=leg.ratio_qty,
            )
            for leg in legs
        ]
        return self.place_spread_order(
            legs=closing_legs,
            qty=qty,
            limit_price=limit_price,
            strategy_name=strategy_name,
        )

    def dispatch_spread_order(
        self,
        *,
        legs: list[SpreadLeg],
        qty: int,
        limit_price: float,
        strategy_name: str,
        position_id: str,
        closing: bool = False,
        close_scheduler: "MlegCloseScheduler | None" = None,
        quote_provider: "Callable[[], MlegQuote | None] | None" = None,
        on_walk_step: "Callable[..., None] | None" = None,
        # Bounded entry walk (opening side). Mutually exclusive with
        # close_scheduler; needs quote_provider. See execution/mleg_entry.py.
        entry_walk: "MlegEntryWalk | None" = None,
        # §10.7 fix-up — engine-side substrate row cloid for spread
        # closes. When supplied, the worker emits a per-submit
        # attach event (cloid, broker_order_id) which gets queued to
        # `_pending_lifecycle_attaches_close` for the engine drain
        # to apply via `attach_or_update_order_id_for_walk_step`.
        # Without this thread, the substrate row stays at
        # order_id=NULL until the close drains, defeating the
        # restart-gap closure on a crash between submit and drain.
        close_substrate_cloid: str | None = None,
        # §10.7 fix-up R3 — trade DB path passed to the worker so it
        # can synchronously persist the broker order_id to the
        # substrate row from its own thread. Closes the durability
        # gap the in-memory queue alone left open. None disables
        # the durable path (legacy callers / tests).
        close_substrate_db_path: str | None = None,
        # Opening-side equivalents.  Kept distinct at the public boundary so
        # callers cannot accidentally bind an entry worker to a close row;
        # both converge on the worker's generic substrate attachment path.
        entry_substrate_cloid: str | None = None,
        entry_substrate_db_path: str | None = None,
    ) -> OrderResult:
        """
        Dispatch an asynchronous MLEG combo via ``SpreadExecutionWorker``
        (11.29 PR 3b). Mirrors how ``place_order`` dispatches the single-leg
        ``OptionsExecutionWorker``.

        ``closing=False`` opens a spread; ``closing=True`` closes one — the
        legs are reversed (each side flipped, ``opening=False``) into the
        ``*_TO_CLOSE`` trade that flattens the position. ``limit_price``
        follows the Alpaca MLEG sign convention: negative net credit to
        open, positive net debit to close.

        The worker submits the combo, watches for the atomic fill via the
        stream, and cancels if unfilled past its timeout. Its terminal
        outcome is pushed onto ``_pending_spread_fills`` tagged with
        ``position_id`` and the ``closing`` flag so ``TradingEngine`` can
        reconcile it against the tracked spread ``Position``.

        Returns immediately with ``OrderResult(ACCEPTED)``. In DRY_RUN a
        synthetic FILLED event is queued onto the drain instead — so the
        engine's dispatch → drain-confirm flow is identical in both modes.
        """
        if closing:
            legs = [
                SpreadLeg(
                    occ_symbol=leg.occ_symbol,
                    side=Side.BUY if leg.side is Side.SELL else Side.SELL,
                    opening=False,
                    ratio_qty=leg.ratio_qty,
                )
                for leg in legs
            ]
        short_leg = next((leg for leg in legs if leg.side is Side.SELL), legs[0])
        rep_symbol = short_leg.occ_symbol
        action = "close" if closing else "open"

        if not closing and not self._entries_allowed():
            logger.warning(
                f"MLEG spread entry blocked before dispatch: {rep_symbol} "
                "(global risk halt active)"
            )
            return self._entry_halt_result(rep_symbol, qty)

        if self._dry_run:
            logger.warning(
                f"DRY RUN — MLEG spread {action} NOT dispatched: {qty}× "
                f"[{', '.join(leg.occ_symbol for leg in legs)}] @ net {limit_price:.2f}"
            )
            with self._pending_spread_lock:
                self._pending_spread_fills.append((
                    position_id, strategy_name, closing, "filled", float(qty),
                    round(limit_price, 2), f"dry-run-{uuid.uuid4().hex[:10]}",
                    round(limit_price, 2),
                ))
            return OrderResult(
                status=OrderStatus.ACCEPTED,
                order_id=f"dry-run-{uuid.uuid4().hex[:10]}",
                symbol=rep_symbol,
                requested_qty=qty,
                filled_qty=0.0,
                avg_fill_price=0.0,
                raw_status="dry_run",
                message=f"dry run — synthetic spread {action} fill queued",
            )

        # Late-bound so the terminal fill can be benchmarked against the
        # limit that was ACTUALLY resting when it filled. A walk (entry or
        # close) submits several prices; benchmarking a rung-3 fill against
        # the rung-1 limit puts a fictitious number into `combo_limit`
        # slippage and `entry_reference_price`. Populated immediately
        # after the worker is constructed and before `.start()`, so the
        # worker thread cannot observe it empty.
        _worker_cell: "dict[str, SpreadExecutionWorker]" = {}

        def _on_fill(
            status: str,
            filled_qty: float,
            avg_price: "float | None",
            order_id: "str | None",
        ) -> None:
            worker = _worker_cell.get("worker")
            effective_limit = (
                worker.effective_limit_price if worker is not None else limit_price
            )
            # None when the order that filled had no limit (market
            # fallback). Preserved as None so log_spread_fill records
            # `unavailable` instead of inventing a benchmark.
            benchmark = (
                None if effective_limit is None else round(effective_limit, 2)
            )
            with self._pending_spread_lock:
                self._pending_spread_fills.append((
                    position_id, strategy_name, closing, status,
                    filled_qty, avg_price, order_id, benchmark,
                ))

        # §10.7 fix-up — per-submit substrate attach. Fires from the
        # worker daemon thread, so we enqueue (cannot touch the
        # shared sqlite3 connection: check_same_thread=True). Engine
        # drains every cycle via `_drain_lifecycle_close_attaches`.
        def _on_submitted(cli_id: str, broker_order_id: str) -> None:
            with self._pending_lifecycle_attaches_lock:
                self._pending_lifecycle_close_attaches.append(
                    (cli_id, broker_order_id, None)
                )

        substrate_cloid = (
            close_substrate_cloid if closing else entry_substrate_cloid
        )
        substrate_db_path = (
            close_substrate_db_path if closing else entry_substrate_db_path
        )
        worker = SpreadExecutionWorker(
            legs=legs,
            qty=qty,
            limit_price=limit_price,
            strategy_name=strategy_name,
            api=self._api,
            stream_manager=self._stream_manager,
            on_fill=_on_fill,
            entry_allowed=None if closing else self._entry_allowed,
            close_scheduler=close_scheduler,
            quote_provider=quote_provider,
            on_walk_step=on_walk_step,
            entry_walk=entry_walk,
            on_submitted=(
                _on_submitted if substrate_cloid is not None else None
            ),
            substrate_cloid=substrate_cloid,
            substrate_db_path=substrate_db_path,
        )
        # Must precede start(): _on_fill only ever runs on the worker
        # thread, which does not exist until start() is called.
        _worker_cell["worker"] = worker
        worker.start()
        return OrderResult(
            status=OrderStatus.ACCEPTED,
            order_id=f"spread-worker-{uuid.uuid4().hex[:10]}",
            symbol=rep_symbol,
            requested_qty=qty,
            filled_qty=0.0,
            avg_fill_price=0.0,
            raw_status="accepted",
            message=f"dispatched to SpreadExecutionWorker ({action})",
        )

    def drain_spread_fills(self) -> list[tuple]:
        """
        Return and clear all MLEG combo fill events reported by background
        ``SpreadExecutionWorker`` threads.

        Each entry is ``(position_id, strategy_name, closing, status_str,
        filled_qty, avg_fill_price, order_id, submitted_limit_price)`` —
        ``closing`` distinguishes a spread open from a spread close.
        ``submitted_limit_price`` is the original signed combo limit used for
        reusable MLEG slippage attribution.
        """
        with self._pending_spread_lock:
            fills = list(self._pending_spread_fills)
            self._pending_spread_fills.clear()
        return fills

    def queue_recovered_spread_outcome(
        self,
        *,
        position_id: str,
        strategy_name: str,
        closing: bool,
        status: str,
        filled_qty: float,
        avg_fill_price: float | None,
        order_id: str | None,
        submitted_limit_price: float | None,
    ) -> None:
        """Queue broker truth recovered without a live MLEG worker.

        Ambiguous submit responses are reconciled later by client order ID.
        Feeding that result through the ordinary spread drain keeps ownership,
        trade logging, and lifecycle transitions identical to a worker report.
        """
        with self._pending_spread_lock:
            self._pending_spread_fills.append((
                position_id,
                strategy_name,
                closing,
                status,
                float(filled_qty),
                avg_fill_price,
                order_id,
                submitted_limit_price,
            ))

    def cancel_order(self, order_id: str) -> bool:
        """Request cancellation by id; True does not mean terminal cancellation."""
        try:
            self._with_retry(
                lambda: self._api.cancel_order_by_id(order_id),
                op_desc=f"cancel_order({order_id})",
                retry_safe=False,
            )
            logger.info(f"cancel requested for order {order_id}")
            return True
        except APIError as e:
            logger.warning(f"cancel_order({order_id}) failed: {e}")
            return False

    def cancel_order_and_confirm(
        self,
        *,
        order_id: str,
        symbol: str,
        requested_qty: float,
        release_qty: float | None = None,
        timeout: float = ORDER_CANCEL_CONFIRM_TIMEOUT_SECONDS,
        interval: float = 0.25,
    ) -> OrderResult:
        """Request cancellation and wait for broker-terminal truth.

        alpaca-py's ``cancel_order_by_id`` returns ``None`` when the DELETE
        request is accepted; it does not prove that the order is canceled.
        Callers that submit another close-side order must use this method so
        the old order cannot continue reserving the same shares.
        """
        request_error: Exception | None = None
        try:
            self._with_retry(
                lambda: self._api.cancel_order_by_id(order_id),
                op_desc=f"cancel_order({order_id})",
                retry_safe=False,
            )
            logger.info(f"cancel requested for order {order_id}; awaiting terminal status")
        except (
            APIError,
            RequestsConnectionError,
            RequestsTimeout,
            ConnectionError,
            TimeoutError,
        ) as exc:
            # A failed or timed-out DELETE does not establish broker state.
            # Read the order anyway: it may already be terminal, or Alpaca may
            # have accepted an ambiguous request before the response failed.
            request_error = exc
            logger.warning(
                f"cancel request for {order_id} raised {type(exc).__name__}; "
                "reconciling broker order status before proceeding"
            )

        try:
            settled = self._poll_until_terminal(
                order_id=order_id,
                symbol=symbol,
                requested_qty=requested_qty,
                timeout=timeout,
                interval=interval,
            )
        except Exception as exc:
            detail = f"cancel status reconciliation failed: {exc}"
            if request_error is not None:
                detail = f"cancel request failed ({request_error}); {detail}"
            return OrderResult(
                status=OrderStatus.UNKNOWN,
                order_id=order_id,
                symbol=symbol,
                requested_qty=requested_qty,
                filled_qty=0.0,
                avg_fill_price=None,
                raw_status=None,
                message=detail,
            )
        if settled.status is not OrderStatus.CANCELED or settled.filled_qty > 0:
            return settled
        if release_qty is None:
            return settled
        if self.wait_for_position_qty_available(
            symbol=symbol,
            required_qty=release_qty,
            timeout=timeout,
            interval=interval,
        ):
            return settled
        return replace(
            settled,
            status=OrderStatus.UNKNOWN,
            message=(
                f"cancellation reached {settled.raw_status}, but Alpaca did not "
                f"release {release_qty:g} {symbol} shares before timeout"
            ),
        )

    def wait_for_position_qty_available(
        self,
        *,
        symbol: str,
        required_qty: float,
        timeout: float = ORDER_CANCEL_CONFIRM_TIMEOUT_SECONDS,
        interval: float = 0.25,
    ) -> bool:
        """Wait until Alpaca reports enough unreserved position quantity."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                position = self._with_retry(
                    lambda: self._api.get_open_position(symbol),
                    op_desc=f"get_open_position({symbol})",
                )
            except APIError as exc:
                if getattr(exc, "status_code", None) == 404:
                    return False
                logger.warning(
                    f"could not verify released quantity for {symbol}: {exc}"
                )
                return False
            except Exception as exc:
                logger.warning(
                    f"could not verify released quantity for {symbol}: {exc}"
                )
                return False
            raw_available = getattr(position, "qty_available", None)
            if raw_available is not None:
                try:
                    if abs(float(raw_available)) + 1e-9 >= required_qty:
                        return True
                except (TypeError, ValueError):
                    pass
            if time.monotonic() >= deadline:
                return False
            time.sleep(interval)

    def close_position(
        self,
        symbol: str,
        *,
        poll_timeout: float = ORDER_CONFIRM_TIMEOUT_SECONDS,
        poll_interval: float = 1.0,
        position_uid: str | None = None,
        operator_command_uid: str | None = None,
        partial_qty: float | None = None,
    ) -> OrderResult:
        """
        Liquidate an open position with a market order. Used for hard-risk
        exits (engine stop-out, kill-switch liquidation) — always MARKET,
        ignoring any strategy preferred order type.

        Open SELL orders on the same symbol (typically the OTO stop_loss leg
        attached at entry) are canceled first; unrelated BUY orders are left
        alone. Alpaca otherwise reserves shares against close-side siblings
        and rejects the close as
        "insufficient qty available". A hard exit must not fail because of an
        already-attached stop.

        P-6: when ``position_uid`` is supplied, an ``exit`` substrate
        row is recorded with the broker-assigned identifiers from
        the close response (Alpaca's close-position API generates
        the client_order_id internally). Callers without the uid
        (legacy tests, ad-hoc REPL use) pass None and the substrate
        write is skipped — the broker close still executes.

        Phase C: ``operator_command_uid`` and ``partial_qty`` are
        operator-driven extensions. When ``operator_command_uid`` is
        supplied, the substrate row is tagged ``origin_kind='operator'``
        with the command uid. When ``partial_qty`` is supplied (and
        smaller than the current position qty), the broker submits a
        market reduce instead of a full liquidation; the substrate row
        is recorded with ``role='partial_close'``. The two kwargs are
        independent — strategy-driven partial closes (a future
        enhancement) would pass ``partial_qty`` without
        ``operator_command_uid``.
        """
        positions = self.get_positions()
        if symbol not in positions:
            raise BrokerError(f"no open position for {symbol}")
        total_qty = abs(positions[symbol].qty)
        # Phase C: validate + clamp partial_qty.
        if partial_qty is not None:
            if partial_qty <= 0:
                raise BrokerError(
                    f"close_position(partial_qty={partial_qty}) must be > 0"
                )
            if partial_qty > total_qty:
                raise BrokerError(
                    f"close_position(partial_qty={partial_qty}) exceeds "
                    f"current qty {total_qty} for {symbol}"
                )
            qty = float(partial_qty)
            is_partial = True
        else:
            qty = total_qty
            is_partial = False

        # Cancel close-side sibling orders so their shares/contracts are
        # freed for the close.  BUY orders do not reserve the held position
        # and must not be canceled merely because they share a symbol.
        cancel_failures: list[str] = []
        canceled_sell_orders = 0
        for o in self.get_open_orders():
            if o.symbol == symbol and o.side is Side.SELL:
                outcome = self.cancel_order_and_confirm(
                    order_id=o.order_id,
                    symbol=symbol,
                    requested_qty=o.qty,
                )
                if (
                    outcome.status is not OrderStatus.CANCELED
                    or outcome.filled_qty > 0
                ):
                    cancel_failures.append(o.order_id)
                else:
                    canceled_sell_orders += 1
        if cancel_failures:
            message = (
                "could not confirm cancellation of close-side order(s): "
                + ", ".join(cancel_failures)
            )
            logger.error(f"close_position({symbol}) refused: {message}")
            return OrderResult(
                status=OrderStatus.REJECTED,
                order_id=None,
                symbol=symbol,
                requested_qty=qty,
                filled_qty=0.0,
                avg_fill_price=None,
                raw_status=None,
                message=message,
            )
        if canceled_sell_orders and not self.wait_for_position_qty_available(
            symbol=symbol,
            required_qty=qty,
        ):
            message = (
                "sell cancellation reached terminal status, but Alpaca did not "
                "release the position quantity before timeout"
            )
            logger.error(f"close_position({symbol}) refused: {message}")
            return OrderResult(
                status=OrderStatus.REJECTED,
                order_id=None,
                symbol=symbol,
                requested_qty=qty,
                filled_qty=0.0,
                avg_fill_price=None,
                raw_status=None,
                message=message,
            )

        try:
            if is_partial:
                # ClosePositionRequest supports qty + percentage; we
                # pass qty as a string per the alpaca-py contract.
                from alpaca.trading.requests import ClosePositionRequest as _CPR
                order = self._with_retry(
                    lambda: self._api.close_position(
                        symbol, close_options=_CPR(qty=str(qty)),
                    ),
                    op_desc=f"close_position({symbol}, partial={qty})",
                    retry_safe=False,
                )
            else:
                order = self._with_retry(
                    lambda: self._api.close_position(symbol),
                    op_desc=f"close_position({symbol})",
                    retry_safe=False,
                )
        except APIError as e:
            logger.error(f"close_position({symbol}) failed: {e}")
            return OrderResult(
                status=OrderStatus.REJECTED,
                order_id=None,
                symbol=symbol,
                requested_qty=qty,
                filled_qty=0,
                avg_fill_price=None,
                raw_status=None,
                message=str(e),
            )
        order_id = str(order.id)
        # P-6: record the exit substrate row. Alpaca's close-position
        # API generates the client_order_id internally, so we read it
        # off the response. POST-submit semantics — the broker close
        # is already accepted; substrate failure is logged CRITICAL
        # and absorbed.
        close_client_id = str(
            getattr(order, "client_order_id", None) or order_id
        )
        self._lifecycle_orders_record_exit(
            position_uid=position_uid,
            client_order_id=close_client_id,
            broker_order_id=order_id,
            qty=float(qty),
            role="partial_close" if is_partial else "exit",
            origin_kind="operator" if operator_command_uid else "bot",
            operator_command_uid=operator_command_uid,
        )
        stream_event: threading.Event | None = None
        if self._stream_manager is not None:
            stream_event = self._stream_manager.watch(close_client_id)
            self._stream_manager.bind_submitted_order(
                client_order_id=close_client_id,
                order_id=order_id,
            )
        try:
            return self._wait_for_fill(
                order_id=order_id,
                symbol=symbol,
                requested_qty=qty,
                timeout=poll_timeout,
                interval=poll_interval,
                stream_event=stream_event,
            )
        except Exception as e:
            return self._unknown_after_submit(
                order_id=order_id,
                symbol=symbol,
                requested_qty=qty,
                error=e,
            )

    def settle_close_order(
        self,
        result: OrderResult,
        *,
        poll_timeout: float = ORDER_CONFIRM_TIMEOUT_SECONDS,
        poll_interval: float = 1.0,
    ) -> OrderResult:
        """Make a timed-out partial close safe to reason about.

        Alpaca's ``partially_filled`` status is non-terminal: its unfilled
        remainder can still execute.  A caller must not place a residual stop
        alongside that working SELL order.  Cancel the remainder, wait for a
        terminal broker state, and return the final cumulative fill.  A
        canceled order with fills is represented as local ``PARTIAL``; failure
        to prove terminality is ``UNKNOWN``.
        """
        if result.status is not OrderStatus.PARTIAL:
            return result
        if not result.order_id:
            return replace(
                result,
                status=OrderStatus.UNKNOWN,
                message="partial close has no broker order id to settle",
            )
        if not self.cancel_order(result.order_id):
            try:
                observed = self.reconcile_submitted_order(
                    order_id=result.order_id,
                    symbol=result.symbol,
                    requested_qty=result.requested_qty,
                )
            except Exception as exc:
                return replace(
                    result,
                    status=OrderStatus.UNKNOWN,
                    message=f"partial close cancellation/reconcile failed: {exc}",
                )
            if observed.status is OrderStatus.FILLED:
                return observed
            return replace(
                observed,
                status=OrderStatus.UNKNOWN,
                message=(
                    "partial close remainder cancellation was not confirmed; "
                    "broker order may still be working"
                ),
            )
        settled = self._poll_until_terminal(
            order_id=result.order_id,
            symbol=result.symbol,
            requested_qty=result.requested_qty,
            timeout=poll_timeout,
            interval=poll_interval,
        )
        if settled.status is OrderStatus.CANCELED and settled.filled_qty > 0:
            return replace(
                settled,
                status=OrderStatus.PARTIAL,
                message=(
                    f"partial: filled {settled.filled_qty}/"
                    f"{settled.requested_qty}; remainder canceled"
                ),
            )
        if settled.status is OrderStatus.PARTIAL:
            return replace(
                settled,
                status=OrderStatus.UNKNOWN,
                message=(
                    "partial close remained non-terminal after cancellation "
                    "deadline"
                ),
            )
        return settled

    def place_protective_stop(
        self,
        *,
        symbol: str,
        qty: int,
        stop_price: float,
        client_order_id_prefix: str = "repair-stop",
        client_order_id: str | None = None,
        position_uid: str | None = None,
    ) -> OpenOrder:
        """
        Submit a standalone protective SELL stop as a simple GTC order.

        Used by engine reconciliation when a managed long position exists
        without any broker-side protective stop.

        P-4: when ``position_uid`` is supplied, a ``protective_stop``
        substrate row is recorded for the stop. Callers that don't
        have the uid handy (legacy tests, ad-hoc REPL use) pass None
        and the substrate write is skipped — the broker order still
        goes out.
        """
        client_order_id = client_order_id or (
            f"{client_order_id_prefix}-{uuid.uuid4().hex[:10]}"
        )
        order_request = StopOrderRequest(
            symbol=symbol,
            qty=qty,
            side=AlpacaOrderSide.SELL,
            time_in_force=TimeInForce.GTC,
            stop_price=round(stop_price, 2),
            client_order_id=client_order_id,
        )
        logger.warning(
            f"repairing protective stop for {symbol}: "
            f"sell {qty} stop @ ${stop_price:.2f} (client_id={client_order_id})"
        )
        order = self._with_retry(
            lambda: self._api.submit_order(order_request),
            op_desc=f"submit_repair_stop({symbol})",
            retry_safe=False,
        )
        return self._adopt_protective_stop_order(
            order=order,
            position_uid=position_uid,
            client_order_id=client_order_id,
            stop_price=float(stop_price),
            qty=float(qty),
        )

    def _adopt_protective_stop_order(
        self,
        *,
        order,
        position_uid: str | None,
        client_order_id: str,
        stop_price: float,
        qty: float,
    ) -> OpenOrder:
        """Register a broker-confirmed standalone stop in local substrates."""
        self._register_standalone_stop_leg(order)
        # P-4: record the substrate row only after broker acceptance. The
        # helper also covers a submit recovered by exact client_order_id.
        self._lifecycle_orders_record_protective_stop(
            position_uid=position_uid,
            client_order_id=client_order_id,
            broker_order_id=str(order.id),
            stop_price=stop_price,
            qty=qty,
            parent_order_id=None,
            order_class="simple",
        )
        normalized = self._to_open_order(order)
        if normalized is None:
            raise BrokerError(
                f"broker returned malformed protective stop {getattr(order, 'id', None)}"
            )
        return normalized

    def _reconcile_protective_stop_submit(
        self,
        *,
        client_order_id: str,
        symbol: str,
        qty: int,
        stop_price: float,
        position_uid: str | None,
    ) -> tuple[bool, OpenOrder | None]:
        """Resolve one ambiguous stop submit by its idempotency key.

        Returns ``(found, order)``. ``found=False`` means Alpaca returned 404.
        A found zero-fill terminal rejection/cancel returns ``(True, None)``;
        a working stop is adopted. Any fill suppresses fallback submission.
        """
        try:
            order = self._with_retry(
                lambda: self._api.get_order_by_client_id(client_order_id),
                op_desc=f"get_order_by_client_id({client_order_id})",
            )
        except APIError as exc:
            if getattr(exc, "status_code", None) == 404:
                return False, None
            raise

        status_value = getattr(order, "status", None)
        raw_status = str(
            status_value.value
            if hasattr(status_value, "value")
            else status_value or ""
        ).lower()
        filled_qty = float(getattr(order, "filled_qty", 0) or 0)
        if filled_qty > 0 or raw_status in {"filled", "stopped"}:
            raise BrokerError(
                f"protective stop {client_order_id} filled while its submit "
                "response was unclear; fallback suppressed"
            )
        if raw_status in {
            "canceled", "cancelled", "expired", "rejected", "done_for_day",
        }:
            return True, None
        return True, self._adopt_protective_stop_order(
            order=order,
            position_uid=position_uid,
            client_order_id=client_order_id,
            stop_price=float(getattr(order, "stop_price", None) or stop_price),
            qty=float(qty),
        )

    def replace_day_stop_with_standalone_gtc(
        self,
        *,
        symbol: str,
        stop_order_id: str,
        qty: float,
        stop_price: float,
        client_order_id_prefix: str = "equity-stop-gtc",
        position_uid: str | None = None,
    ) -> OpenOrder:
        """Replace an attached DAY stop with a standalone GTC stop."""
        return self.replace_protective_stop_with_standalone_gtc(
            symbol=symbol,
            stop_order_id=stop_order_id,
            qty=qty,
            stop_price=stop_price,
            fallback_stop_price=stop_price,
            client_order_id_prefix=client_order_id_prefix,
            position_uid=position_uid,
        )

    def replace_protective_stop_with_standalone_gtc(
        self,
        *,
        symbol: str,
        stop_order_id: str,
        qty: float,
        stop_price: float,
        fallback_stop_price: float,
        client_order_id_prefix: str = "equity-stop-gtc",
        position_uid: str | None = None,
    ) -> OpenOrder:
        """Replace an exact protective stop, restoring the old level on failure.

        Verified against Alpaca docs/SDK on 2026-07-09: advanced OTO child
        orders cannot be promoted by changing ``time_in_force`` via replace.
        Alpaca documents OTO replacement as unsupported, and paper rejected
        this exact PATCH with "time_in_force cannot be changed for advanced
        orders". Rebuild the protection as cancel-child + simple GTC stop.
        """
        whole_qty = int(qty)
        if whole_qty < 1 or abs(float(qty) - whole_qty) > 1e-9:
            raise BrokerError(
                f"equity stop rebuild requires positive whole-share qty: {qty}"
            )
        if stop_price <= 0:
            raise BrokerError(
                f"equity stop rebuild requires positive stop price: {stop_price}"
            )
        if fallback_stop_price <= 0:
            raise BrokerError(
                "equity stop rebuild requires positive fallback stop price: "
                f"{fallback_stop_price}"
            )
        if not stop_order_id:
            raise BrokerError("equity stop rebuild requires existing stop order id")

        logger.warning(
            f"rebuilding protective stop {stop_order_id} as standalone GTC: "
            f"sell {whole_qty} {symbol} @ ${stop_price:.2f}"
        )
        cancellation = self.cancel_order_and_confirm(
            order_id=stop_order_id,
            symbol=symbol,
            requested_qty=whole_qty,
            release_qty=whole_qty,
        )
        if (
            cancellation.status is not OrderStatus.CANCELED
            or cancellation.filled_qty > 0
        ):
            raise BrokerError(
                f"protective stop {stop_order_id} cancellation was not "
                f"confirmed without fills: {cancellation.message}"
            )
        if self._stream_manager is not None:
            self._stream_manager.unregister_stop_leg(stop_order_id)
        target_client_order_id = (
            f"{client_order_id_prefix}-{uuid.uuid4().hex[:10]}"
        )
        try:
            return self.place_protective_stop(
                symbol=symbol,
                qty=whole_qty,
                stop_price=stop_price,
                client_order_id_prefix=client_order_id_prefix,
                client_order_id=target_client_order_id,
                position_uid=position_uid,
            )
        except (
            APIError,
            RequestsConnectionError,
            RequestsTimeout,
            ConnectionError,
            TimeoutError,
        ) as primary_exc:
            if is_ambiguous_write_error(primary_exc):
                try:
                    found, recovered = self._reconcile_protective_stop_submit(
                        client_order_id=target_client_order_id,
                        symbol=symbol,
                        qty=whole_qty,
                        stop_price=stop_price,
                        position_uid=position_uid,
                    )
                except BrokerError:
                    raise
                except Exception as reconcile_exc:
                    logger.warning(
                        f"{symbol}: target stop submit was ambiguous and exact "
                        f"client-id lookup failed: {reconcile_exc}"
                    )
                    found, recovered = False, None
                if recovered is not None:
                    logger.warning(
                        f"{symbol}: recovered ambiguous target stop "
                        f"{recovered.order_id} by client_order_id"
                    )
                    return recovered
                # Reuse the same client id after a 404/unclear lookup. Alpaca's
                # uniqueness constraint makes the fallback idempotent if the
                # first request is merely delayed. A known terminal rejection
                # gets a fresh id because the old one is already consumed.
                fallback_client_order_id = (
                    None if found else target_client_order_id
                )
            else:
                fallback_client_order_id = None
            logger.critical(
                f"{symbol}: replacement stop @ ${stop_price:.2f} failed after "
                f"cancel; restoring prior protection @ ${fallback_stop_price:.2f}"
            )
            try:
                return self.place_protective_stop(
                    symbol=symbol,
                    qty=whole_qty,
                    stop_price=fallback_stop_price,
                    client_order_id_prefix=f"{client_order_id_prefix}-fallback",
                    client_order_id=fallback_client_order_id,
                    position_uid=position_uid,
                )
            except Exception as fallback_exc:
                for candidate_client_id, candidate_stop in {
                    target_client_order_id: stop_price,
                    fallback_client_order_id: fallback_stop_price,
                }.items():
                    if candidate_client_id is None:
                        continue
                    try:
                        _found, recovered = (
                            self._reconcile_protective_stop_submit(
                                client_order_id=candidate_client_id,
                                symbol=symbol,
                                qty=whole_qty,
                                stop_price=candidate_stop,
                                position_uid=position_uid,
                            )
                        )
                    except BrokerError:
                        raise
                    except Exception:
                        continue
                    if recovered is not None:
                        logger.warning(
                            f"{symbol}: recovered protective stop "
                            f"{recovered.order_id} after fallback response failed"
                        )
                        return recovered
                raise BrokerError(
                    f"replacement stop failed ({primary_exc}); restoration also "
                    f"failed ({fallback_exc})"
                ) from fallback_exc

    def replace_standalone_equity_stop(
        self,
        *,
        symbol: str,
        order_id: str,
        qty: float,
        stop_price: float,
        client_order_id_prefix: str = "equity-stop-replace",
        position_uid: str | None = None,
    ) -> OpenOrder:
        """Atomically reprice a simple equity GTC stop through Alpaca PATCH."""
        whole_qty = int(qty)
        if whole_qty < 1 or abs(float(qty) - whole_qty) > 1e-9:
            raise BrokerError(
                f"equity stop replacement requires whole-share qty: {qty}"
            )
        if not order_id:
            raise BrokerError("equity stop replacement requires an order id")
        if stop_price <= 0:
            raise BrokerError(
                f"equity stop replacement requires positive stop price: {stop_price}"
            )

        client_order_id = f"{client_order_id_prefix}-{uuid.uuid4().hex[:10]}"
        request = ReplaceOrderRequest(
            qty=whole_qty,
            time_in_force=TimeInForce.GTC,
            stop_price=round(stop_price, 2),
            client_order_id=client_order_id,
        )
        logger.warning(
            f"replacing standalone equity stop {order_id}: sell {whole_qty} "
            f"{symbol} @ ${stop_price:.2f} (client_id={client_order_id})"
        )
        order = self._with_retry(
            lambda: self._api.replace_order_by_id(order_id, request),
            op_desc=f"replace_equity_stop({order_id})",
            retry_safe=False,
        )
        if self._stream_manager is not None:
            self._stream_manager.unregister_stop_leg(order_id)
        self._register_standalone_stop_leg(order)
        self._lifecycle_orders_record_stop(
            position_uid=position_uid,
            role="replacement_stop",
            client_order_id=client_order_id,
            broker_order_id=str(order.id),
            stop_price=float(stop_price),
            qty=float(whole_qty),
            parent_order_id=None,
            order_class="simple",
            replaces_order_id=order_id,
        )
        return self._to_open_order(order)

    def submit_option_gtc_stop(
        self,
        *,
        symbol: str,
        qty: float,
        stop_price: float,
        client_order_id_prefix: str = "opt-trail-stop",
        client_order_id: str | None = None,
        position_uid: str | None = None,
    ) -> OpenOrder:
        """Submit a durable GTC SELL stop for a single-leg option position.

        Options-side P-4: when ``position_uid`` is supplied, the new
        broker order is recorded in the per-order substrate as a
        ``role='protective_stop'`` row keyed under ``position_uid``.
        Callers without the uid (legacy tests) pass None and the
        substrate write is skipped — the broker order still goes out.
        The substrate row's autoincrement id is the FK target for
        ``option_trailing_stops.lifecycle_order_id``.
        """
        if qty <= 0:
            raise BrokerError(f"option stop qty must be positive for {symbol}: {qty}")
        whole_qty = int(qty)
        if abs(float(qty) - whole_qty) > 1e-9:
            raise BrokerError(
                f"option stop qty must be a whole contract for {symbol}: {qty}"
            )
        if stop_price <= 0:
            raise BrokerError(
                f"option stop price must be positive for {symbol}: {stop_price}"
            )
        client_order_id = client_order_id or (
            f"{client_order_id_prefix}-{uuid.uuid4().hex[:10]}"
        )
        order_request = StopOrderRequest(
            symbol=symbol,
            qty=whole_qty,
            side=AlpacaOrderSide.SELL,
            time_in_force=TimeInForce.GTC,
            stop_price=round(stop_price, 2),
            client_order_id=client_order_id,
        )
        logger.warning(
            f"submitting option GTC trailing stop for {symbol}: "
            f"sell {qty:g} stop @ ${stop_price:.2f} "
            f"(client_id={client_order_id})"
        )
        order = self._with_retry(
            lambda: self._api.submit_order(order_request),
            op_desc=f"submit_option_gtc_stop({symbol})",
            retry_safe=False,
        )
        self._register_standalone_stop_leg(order)
        # Options-side P-4: substrate row is the foundation-owned
        # protective_stop record. POST-submit semantics — the broker
        # stop is already live; substrate failure logs CRITICAL and
        # is absorbed so the broker order isn't orphaned.
        self._lifecycle_orders_record_protective_stop(
            position_uid=position_uid,
            client_order_id=client_order_id,
            broker_order_id=str(order.id),
            stop_price=float(stop_price),
            qty=float(whole_qty),
            parent_order_id=None,
            order_class="simple",
        )
        return self._to_open_order(order)

    def replace_option_stop(
        self,
        *,
        order_id: str,
        qty: float,
        stop_price: float,
        client_order_id_prefix: str = "opt-trail-stop",
        client_order_id: str | None = None,
        position_uid: str | None = None,
    ) -> OpenOrder:
        """Atomically ratchet an open option stop and enforce GTC duration.

        Options-side P-5: when ``position_uid`` is supplied, the
        replacement is recorded in the substrate as a
        ``role='replacement_stop'`` row with
        ``replaces_order_id=order_id``. The old protective_stop row
        terminates async when the broker emits the canceled event for
        the superseded order (handled by ``apply_order_event``).
        Callers without the uid pass None and the substrate write is
        skipped — the broker order still goes out.
        """
        if not order_id:
            raise BrokerError("option stop replacement requires an order id")
        if qty <= 0:
            raise BrokerError(f"option replacement qty must be positive: {qty}")
        whole_qty = int(qty)
        if abs(float(qty) - whole_qty) > 1e-9:
            raise BrokerError(
                f"option replacement qty must be a whole contract: {qty}"
            )
        if stop_price <= 0:
            raise BrokerError(
                f"option replacement stop price must be positive: {stop_price}"
            )
        client_order_id = client_order_id or (
            f"{client_order_id_prefix}-{uuid.uuid4().hex[:10]}"
        )
        request = ReplaceOrderRequest(
            qty=whole_qty,
            time_in_force=TimeInForce.GTC,
            stop_price=round(stop_price, 2),
            client_order_id=client_order_id,
        )
        logger.warning(
            f"replacing option trailing stop {order_id}: "
            f"sell {whole_qty} new GTC stop @ ${stop_price:.2f} "
            f"(client_id={client_order_id})"
        )
        order = self._with_retry(
            lambda: self._api.replace_order_by_id(order_id, request),
            op_desc=f"replace_option_stop({order_id})",
            retry_safe=False,
        )
        if self._stream_manager is not None:
            self._stream_manager.unregister_stop_leg(order_id)
        self._register_standalone_stop_leg(order)
        # Options-side P-5: replacement_stop substrate row with
        # replaces_order_id tying the new row to the order it
        # superseded so apply_order_event can resolve the lineage.
        self._lifecycle_orders_record_stop(
            position_uid=position_uid,
            role="replacement_stop",
            client_order_id=client_order_id,
            broker_order_id=str(order.id),
            stop_price=float(stop_price),
            qty=float(whole_qty),
            parent_order_id=None,
            order_class="simple",
            replaces_order_id=order_id,
        )
        return self._to_open_order(order)

    # ── Internals ────────────────────────────────────────────────────────

    def _wait_for_fill(
        self,
        *,
        order_id: str,
        symbol: str,
        requested_qty: float,
        timeout: float,
        interval: float,
        stream_event: threading.Event | None,
    ) -> OrderResult:
        """
        Stream-first fill detection with REST polling fallback.

        If a stream_event is provided, waits up to `timeout` seconds for the
        WebSocket to deliver a terminal update. On success, builds the result
        from the stream data (no REST call). On timeout or missing update,
        falls back to a single-pass REST poll.

        If no stream is wired, delegates directly to _poll_until_terminal.
        """
        wait_started = time.monotonic()
        stream_seconds = 0.0
        rest_seconds = 0.0
        path = "rest_only"
        try:
            if stream_event is not None:
                path = "stream"
                stream_started = time.monotonic()
                fired = stream_event.wait(timeout=timeout)
                stream_seconds = time.monotonic() - stream_started
                if fired:
                    update = (
                        self._stream_manager.get_update(order_id)
                        if self._stream_manager is not None
                        else None
                    )
                    if update is not None:
                        return self._build_result_from_stream(update, symbol, requested_qty)
                # Stream timed out or update was None — fall back to a short REST check.
                path = "stream_then_rest"
                logger.debug(
                    f"{symbol} order {order_id}: stream timeout, falling back to REST"
                )
                rest_started = time.monotonic()
                try:
                    return self._poll_until_terminal(
                        order_id=order_id,
                        symbol=symbol,
                        requested_qty=requested_qty,
                        timeout=interval * 3,
                        interval=interval,
                    )
                finally:
                    rest_seconds = time.monotonic() - rest_started

            rest_started = time.monotonic()
            try:
                return self._poll_until_terminal(
                    order_id=order_id,
                    symbol=symbol,
                    requested_qty=requested_qty,
                    timeout=timeout,
                    interval=interval,
                )
            finally:
                rest_seconds = time.monotonic() - rest_started
        finally:
            logger.info(
                f"order wait {symbol}: path={path}, "
                f"stream={stream_seconds:.3f}s, rest={rest_seconds:.3f}s, "
                f"total={time.monotonic() - wait_started:.3f}s"
            )
            if self._stream_manager is not None:
                self._stream_manager.unwatch(order_id)

    @staticmethod
    def _build_result_from_stream(
        update,
        symbol: str,
        requested_qty: float,
    ) -> "OrderResult":
        """Build an OrderResult from a terminal TradeUpdate (WebSocket path)."""
        event_val = (
            update.event.value
            if hasattr(update.event, "value")
            else str(update.event)
        )
        _STATUS_MAP = {
            "fill": OrderStatus.FILLED,
            "canceled": OrderStatus.CANCELED,
            "expired": OrderStatus.CANCELED,
            "replaced": OrderStatus.CANCELED,
            "rejected": OrderStatus.REJECTED,
        }
        status = _STATUS_MAP.get(event_val, OrderStatus.FILLED)
        # update.qty is the per-execution chunk for this event only.
        # update.order.filled_qty is the cumulative total across all executions — correct for position sizing.
        # Same issue applies to price: update.price is the last-execution price;
        # update.order.filled_avg_price is the VWAP across all partial fills.
        filled_qty = float(update.order.filled_qty or 0)
        raw_avg = update.order.filled_avg_price
        avg_price = float(raw_avg) if raw_avg is not None else None
        order_id = str(update.order.id)
        msg = (
            f"{status.value} (stream): filled {filled_qty}/{requested_qty} "
            f"@ avg {avg_price if avg_price is not None else '—'}"
        )
        logger.info(f"{symbol} order {order_id}: {msg}")
        return OrderResult(
            status=status,
            order_id=order_id,
            symbol=symbol,
            requested_qty=requested_qty,
            filled_qty=filled_qty,
            avg_fill_price=avg_price,
            raw_status=event_val,
            message=msg,
            submitted_at=AlpacaBroker._parse_datetime(getattr(update.order, "submitted_at", None)),
            filled_at=AlpacaBroker._parse_datetime(getattr(update.order, "filled_at", None)),
        )

    def _poll_until_terminal(
        self,
        *,
        order_id: str,
        symbol: str,
        requested_qty: float,
        timeout: float,
        interval: float,
    ) -> OrderResult:
        """
        Poll Alpaca's order-status endpoint until the order reaches a terminal
        state or the deadline expires. On timeout, returns whatever is current
        (often `partially_filled` → PARTIAL, otherwise TIMEOUT).
        """
        deadline = time.monotonic() + timeout
        while True:
            order = self._with_retry(
                lambda: self._api.get_order_by_id(order_id),
                op_desc=f"get_order({order_id})",
            )
            raw = order.status.value if isinstance(order.status, AlpacaOrderStatus) else str(order.status)
            mapped = _ALPACA_TERMINAL.get(raw)
            if mapped is not None and mapped is not OrderStatus.PARTIAL:
                # Truly terminal (filled / rejected / canceled / etc).
                return self._build_result(order, symbol, requested_qty, mapped)
            if time.monotonic() >= deadline:
                # Out of time. If we've got partial fills, surface them.
                filled = float(order.filled_qty or 0)
                if filled > 0:
                    return self._build_result(
                        order, symbol, requested_qty, OrderStatus.PARTIAL
                    )
                return self._build_result(
                    order, symbol, requested_qty, OrderStatus.TIMEOUT
                )
            time.sleep(interval)

    @staticmethod
    def _build_result(
        order, symbol: str, requested_qty: float, status: OrderStatus
    ) -> OrderResult:
        filled = float(order.filled_qty or 0)
        avg = order.filled_avg_price
        avg_price = float(avg) if avg is not None else None
        order_id = str(order.id) if order.id is not None else None
        msg = (
            f"{status.value}: filled {filled}/{requested_qty} "
            f"@ avg {avg_price if avg_price is not None else '—'}"
        )
        logger.info(f"{symbol} order {order_id}: {msg}")
        return OrderResult(
            status=status,
            order_id=order_id,
            symbol=symbol,
            requested_qty=requested_qty,
            filled_qty=filled,
            avg_fill_price=avg_price,
            raw_status=order.status.value if hasattr(order.status, 'value') else str(order.status),
            message=msg,
            submitted_at=AlpacaBroker._parse_datetime(getattr(order, "submitted_at", None)),
            filled_at=AlpacaBroker._parse_datetime(getattr(order, "filled_at", None)),
        )

    @staticmethod
    def _unknown_at_submit(
        *,
        client_order_id: str,
        symbol: str,
        requested_qty: float,
        error: Exception,
        position_uid: str | None = None,
    ) -> OrderResult:
        """Preserve an ambiguous write for client-id/lifecycle recovery."""
        msg = (
            f"submit outcome unknown for client_order_id={client_order_id}: {error}; "
            "query Alpaca by client order id before any retry"
        )
        logger.critical(f"{symbol}: {msg}")
        return OrderResult(
            status=OrderStatus.UNKNOWN,
            order_id=None,
            symbol=symbol,
            requested_qty=requested_qty,
            filled_qty=0,
            avg_fill_price=None,
            raw_status="submit_unknown",
            message=msg,
            position_uid=position_uid,
        )

    @staticmethod
    def _unknown_after_submit(
        *,
        order_id: str,
        symbol: str,
        requested_qty: float,
        error: Exception,
    ) -> OrderResult:
        msg = (
            f"submitted as {order_id}, but fill confirmation failed: {error}"
        )
        logger.warning(f"{symbol} order {order_id}: {msg}")
        return OrderResult(
            status=OrderStatus.UNKNOWN,
            order_id=order_id,
            symbol=symbol,
            requested_qty=requested_qty,
            filled_qty=0,
            avg_fill_price=None,
            raw_status=None,
            message=msg,
        )

    def _register_standalone_stop_leg(self, order) -> None:
        """Register a standalone broker stop order so later stop fills get logged."""
        if self._stream_manager is None:
            return
        order_id = getattr(order, "id", None)
        if order_id is None:
            return
        self._stream_manager.register_stop_leg(str(order_id))

    @staticmethod
    def _find_stop_leg_id(order) -> str | None:
        """Return the SELL stop child id from a nested OTO/bracket order."""
        for leg in getattr(order, "legs", None) or []:
            leg_id = getattr(leg, "id", None)
            leg_type = getattr(leg, "type", None)
            leg_type_val = (
                leg_type.value if hasattr(leg_type, "value") else str(leg_type)
                if leg_type is not None else None
            )
            leg_side = getattr(leg, "side", None)
            leg_side_val = (
                leg_side.value if hasattr(leg_side, "value") else str(leg_side)
                if leg_side is not None else None
            )
            if (
                leg_id is not None
                and leg_type_val in {"stop", "stop_limit"}
                and leg_side_val in {None, "sell"}
            ):
                return str(leg_id)
        return None

    @staticmethod
    def _find_stop_leg_details(order) -> tuple[str, str] | None:
        """Return ``(order_id, client_order_id)`` for the SELL stop
        child leg of an OTO/bracket parent. Both fields are needed
        for the per-order substrate row: client_order_id is the row
        key, order_id is the broker handle that subsequent fill /
        cancel events resolve against.

        Returns None if no stop leg or if client_order_id is missing
        (Alpaca always generates one for bracket children, so the
        latter would indicate a malformed broker response)."""
        for leg in getattr(order, "legs", None) or []:
            leg_id = getattr(leg, "id", None)
            leg_cli = getattr(leg, "client_order_id", None)
            leg_type = getattr(leg, "type", None)
            leg_type_val = (
                leg_type.value if hasattr(leg_type, "value") else str(leg_type)
                if leg_type is not None else None
            )
            leg_side = getattr(leg, "side", None)
            leg_side_val = (
                leg_side.value if hasattr(leg_side, "value") else str(leg_side)
                if leg_side is not None else None
            )
            if (
                leg_id is not None and leg_cli is not None
                and leg_type_val in {"stop", "stop_limit"}
                and leg_side_val in {None, "sell"}
            ):
                return (str(leg_id), str(leg_cli))
        return None

    def _stream_lookup_order_by_id(self, order_id: str):
        """Read-only lookup hook used by StreamManager gap recovery."""
        return self._with_retry(
            lambda: self._api.get_order_by_id(order_id),
            op_desc=f"stream_get_order({order_id})",
        )

    def _stream_lookup_order_by_client_id(self, client_order_id: str):
        """Read-only lookup hook used by StreamManager gap recovery."""
        return self._with_retry(
            lambda: self._api.get_order_by_client_id(client_order_id),
            op_desc=f"stream_get_order_by_client_id({client_order_id})",
        )

    def get_order_by_client_id_for_sweep(
        self, client_order_id: str,
    ) -> object | None:
        """Bounded direct lookup used by the NULL-order_id REST sweep.

        Returns the broker order object on success, ``None`` when
        Alpaca responds 404 (the cloid is unknown to the broker —
        outcome (c) of the sweep). Any other broker error is
        re-raised so the sweep can defer that row to the next cycle
        without consuming protective-order retry budget — mirrors
        the PR #64 audit pattern of using a bounded direct call
        rather than ``_with_retry``.
        """
        try:
            return self._api.get_order_by_client_id(client_order_id)
        except APIError as exc:
            if getattr(exc, "status_code", None) == 404:
                return None
            raise

    def close_connections(self) -> None:
        """Close idle broker HTTP connections between cycles."""
        self._api._session.close()

    @staticmethod
    def _parse_datetime(value) -> datetime | None:
        if isinstance(value, str):
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        return value

    @staticmethod
    def _to_open_order(o) -> OpenOrder | None:
        # Handle both alpaca-py model objects and SimpleNamespace mocks.
        submitted = AlpacaBroker._parse_datetime(getattr(o, "submitted_at", None))
        if submitted is None:
            submitted = datetime.now(timezone.utc)

        order_class = getattr(o, "order_class", None)
        order_class_val = (
            order_class.value if hasattr(order_class, "value") else str(order_class)
            if order_class is not None else None
        )

        # Extract raw string values from enums or plain strings.
        side_raw = getattr(o, "side", None)
        symbol = getattr(o, "symbol", None)
        if side_raw is None or symbol is None:
            if order_class_val == "mleg":
                logger.debug(
                    "Skipping top-level MLEG parent order in open-order snapshot: "
                    f"order_id={getattr(o, 'id', None)} side={side_raw!r} symbol={symbol!r}"
                )
                return None
            raise ValueError(
                f"open order {getattr(o, 'id', None)} missing required side/symbol "
                f"(side={side_raw!r}, symbol={symbol!r})"
            )

        side_val = side_raw.value if hasattr(side_raw, 'value') else str(side_raw)
        type_val = o.type.value if hasattr(o.type, 'value') else str(o.type) if hasattr(o, 'type') and o.type else None
        status_val = o.status.value if hasattr(o.status, 'value') else str(o.status)
        order_id = str(o.id) if o.id is not None else None
        tif_raw = getattr(o, "time_in_force", None)
        if hasattr(tif_raw, "value"):
            tif_val = tif_raw.value
        elif tif_raw is not None:
            tif_val = str(tif_raw)
        else:
            tif_val = None

        return OpenOrder(
            order_id=order_id,
            symbol=symbol,
            side=Side(side_val),
            qty=float(o.qty),
            order_type=OrderType(type_val) if type_val in {ot.value for ot in OrderType} else OrderType.MARKET,
            status=status_val,
            submitted_at=submitted,
            limit_price=float(o.limit_price) if getattr(o, "limit_price", None) else None,
            stop_price=float(o.stop_price) if getattr(o, "stop_price", None) else None,
            client_order_id=getattr(o, "client_order_id", None),
            time_in_force=tif_val,
            order_class=order_class_val,
        )

    @staticmethod
    def _to_closed_order_info(o) -> ClosedOrderInfo | None:
        order_class = getattr(o, "order_class", None)
        order_class_val = (
            order_class.value if hasattr(order_class, "value") else str(order_class)
            if order_class is not None else None
        )
        side_raw = getattr(o, "side", None)
        symbol = getattr(o, "symbol", None)
        if side_raw is None or symbol is None:
            if order_class_val == "mleg":
                logger.debug(
                    "Skipping top-level MLEG parent order in closed-order recovery: "
                    f"order_id={getattr(o, 'id', None)} side={side_raw!r} symbol={symbol!r}"
                )
                return None
            raise ValueError(
                f"closed order {getattr(o, 'id', None)} missing required side/symbol "
                f"(side={side_raw!r}, symbol={symbol!r})"
            )

        side_val = side_raw.value if hasattr(side_raw, "value") else str(side_raw)
        type_val = (
            o.type.value
            if hasattr(o.type, "value")
            else str(o.type)
            if hasattr(o, "type") and o.type
            else None
        )
        status_val = o.status.value if hasattr(o.status, "value") else str(o.status)
        return ClosedOrderInfo(
            order_id=str(o.id),
            client_order_id=getattr(o, "client_order_id", None),
            symbol=o.symbol,
            side=Side(side_val),
            order_type=type_val,
            status=_ALPACA_TERMINAL.get(status_val, OrderStatus.CANCELED),
            raw_status=status_val,
            qty=float(o.qty or 0.0),
            filled_qty=float(o.filled_qty or 0.0),
            avg_fill_price=(
                float(o.filled_avg_price)
                if getattr(o, "filled_avg_price", None) is not None
                else None
            ),
            stop_price=(
                float(o.stop_price)
                if getattr(o, "stop_price", None) is not None
                else None
            ),
            submitted_at=AlpacaBroker._parse_datetime(getattr(o, "submitted_at", None)),
            filled_at=AlpacaBroker._parse_datetime(getattr(o, "filled_at", None)),
        )
