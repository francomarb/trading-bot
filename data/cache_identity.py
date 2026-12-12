"""Track the security behind a ticker without changing bar-cache paths."""

from __future__ import annotations

import fcntl
import json
import os
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID

from loguru import logger

from config import settings


class CacheIdentityError(Exception):
    """The security associated with a cache needs operator review."""


@dataclass(frozen=True)
class CacheIdentity:
    """Accepted identity, unresolved observation, and any confirmed listing floor."""

    asset_id: str
    checked_at: str
    pending_asset_id: str | None = None
    listing_date: str | None = None
    evidence: str | None = None


def _state_path(root: Path, symbol: str) -> Path:
    """Resolve metadata for the ticker shared by all feeds and bar timeframes."""
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9._-]*", symbol):
        raise ValueError(f"unsupported historical ticker {symbol!r}")
    return root / "identity" / f"{symbol}.json"


@contextmanager
def cache_lock(root: Path, symbol: str, *, exclusive: bool = False) -> Iterator[None]:
    """Prevent cache reads and writes while this ticker is being archived."""
    path = _state_path(root, symbol).with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield


def read_identity(root: Path, symbol: str) -> CacheIdentity | None:
    """Read the last accepted and observed asset IDs."""
    try:
        payload = json.loads(_state_path(root, symbol).read_text())
    except FileNotFoundError:
        return None
    return CacheIdentity(**payload)


def _write_identity(root: Path, symbol: str, state: CacheIdentity) -> None:
    """Publish the durable identity record atomically within its directory."""
    path = _state_path(root, symbol)
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        staged = Path(handle.name)
        try:
            json.dump(asdict(state), handle)
            handle.close()
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)


def listing_start(root: Path, symbol: str) -> datetime | None:
    """Return the verified first session or refuse a pending ticker."""
    state = read_identity(root, symbol)
    if state and state.pending_asset_id:
        raise CacheIdentityError(
            f"{symbol}: Alpaca asset ID changed from {state.asset_id} to "
            f"{state.pending_asset_id}. Review with scripts.cache_identity pending."
        )
    if state and state.listing_date:
        return datetime.fromisoformat(state.listing_date).replace(tzinfo=timezone.utc)
    return settings.HISTORICAL_TICKER_LISTING_STARTS.get(symbol)


def _cache_files(root: Path) -> Iterator[Path]:
    """Find live bar files and sidecars, including top-level IEX fallback."""
    for directory in (root, root / "iex", root / "sip"):
        yield from directory.glob("*.parquet")
        yield from directory.glob("*.meta.json")


def _file_symbol(path: Path) -> str:
    """Extract the symbol from a bar file or its sidecar."""
    return path.name.removesuffix(".meta.json").removesuffix(".parquet").rsplit("_", 2)[0]


def observe_assets(
    root: Path,
    assets: Mapping[str, str],
    symbols: set[str],
    checked_at: datetime,
) -> None:
    """Baseline existing caches and flag changed IDs without moving bar files."""
    tracked = symbols | {_file_symbol(path) for path in _cache_files(root)}
    tracked |= {path.stem for path in (root / "identity").glob("*.json")}
    for symbol in sorted(tracked.intersection(assets)):
        current_id = assets[symbol]
        state = read_identity(root, symbol)
        if state and current_id == (state.pending_asset_id or state.asset_id):
            continue
        with cache_lock(root, symbol, exclusive=True):
            state = read_identity(root, symbol)
            if state is None:
                _write_identity(root, symbol, CacheIdentity(current_id, checked_at.isoformat()))
                continue
            if checked_at <= datetime.fromisoformat(state.checked_at):
                continue
            if current_id in {state.asset_id, state.pending_asset_id}:
                continue
            _write_identity(root, symbol, CacheIdentity(
                state.asset_id, checked_at.isoformat(), current_id, state.listing_date, state.evidence,
            ))
            logger.warning(
                f"{symbol}: historical cache identity needs review "
                f"({state.asset_id} → {current_id}); existing bars preserved"
            )


def pending_identities(root: Path) -> dict[str, CacheIdentity]:
    """List identities awaiting operator review."""
    result = {}
    for path in sorted((root / "identity").glob("*.json")):
        state = read_identity(root, path.stem)
        if state is not None and state.pending_asset_id:
            result[path.stem] = state
    return result


def resolve_identity(
    root: Path,
    symbol: str,
    previous_asset_id: str,
    expected_asset_id: str,
    current_asset_id: Callable[[str], str],
    *,
    evidence: str,
    first_session: date | None,
) -> Path | None:
    """Accept a verified continuation or archive only a confirmed reused ticker."""
    with cache_lock(root, symbol, exclusive=True):
        state = read_identity(root, symbol)
        if not state or (state.asset_id, state.pending_asset_id) != (
            previous_asset_id, expected_asset_id,
        ):
            raise CacheIdentityError(f"{symbol}: pending asset ID changed or is absent")
        now = datetime.now(timezone.utc)
        if not evidence.strip():
            raise ValueError("provide the source confirming the resolution")
        if first_session is not None and first_session > now.date():
            raise ValueError("first trading session is in the future")
        actual_id = current_asset_id(symbol)
        matches_previous = first_session is None and actual_id == state.asset_id
        if actual_id != expected_asset_id and not matches_previous:
            raise CacheIdentityError(f"{symbol}: Alpaca now reports {actual_id}; refresh the review")
        destination_root = (
            root / "quarantine" / f"reuse-{symbol}-{UUID(previous_asset_id)}-{UUID(expected_asset_id)}"
        )
        archive = None
        if first_session is not None:
            archive = destination_root
            for path in list(_cache_files(root)):
                if _file_symbol(path) == symbol:
                    destination = archive / path.relative_to(root)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    if destination.exists():
                        raise CacheIdentityError(f"archive already contains {destination}")
                    os.replace(path, destination)
        elif destination_root.exists():
            raise CacheIdentityError(f"{symbol}: a reuse archive is already in progress")
        floor = first_session.isoformat() if first_session is not None else state.listing_date
        # Leave the ticker blocked until all files are archived. If interrupted,
        # the same resolution can finish moving the remaining files.
        _write_identity(root, symbol, CacheIdentity(
            actual_id, now.isoformat(), listing_date=floor, evidence=evidence.strip(),
        ))
        return archive


class CacheIdentityMonitor:
    """Poll one bulk asset catalog at startup, periodically, and for new symbols."""

    def __init__(
        self,
        root: Path,
        load_assets: Callable[[], Mapping[str, str]],
        symbols: Callable[[], set[str]],
    ) -> None:
        """Keep qualifying checks independent of individual bar requests."""
        self.root = root
        self.load_assets = load_assets
        self.symbols = symbols
        self.last_attempt: datetime | None = None
        self.watched: set[str] = set()

    def __call__(self) -> None:
        """Check on cadence and when new symbols are admitted to the watchlist."""
        now = datetime.now(timezone.utc)
        symbols = self.symbols()
        if (
            self.last_attempt is not None
            and now - self.last_attempt < timedelta(seconds=settings.HISTORICAL_IDENTITY_CHECK_SECONDS)
            and symbols <= self.watched
        ):
            return
        self.last_attempt = now
        self.watched = set(symbols)
        observe_assets(self.root, self.load_assets(), symbols, now)
