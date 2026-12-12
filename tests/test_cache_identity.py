"""Verify asset changes at the normal historical fetch boundary."""

from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import UUID

import pandas as pd
import pytest

from data import cache_identity, fetcher
from execution.broker import AlpacaBroker


_OLD = str(UUID(int=1))
_NEW = str(UUID(int=2))
_OTHER = str(UUID(int=3))
_FIRST = datetime(2024, 6, 3, tzinfo=timezone.utc)


class TestCacheIdentity:
    """The same ticker can refer to different securities over time."""

    def test_changed_id_preserves_files_until_confirmed_reuse(
        self, tmp_cache_dir, monkeypatch, make_ohlcv,
    ) -> None:
        """Rebuild only the confirmed symbol, with its new listing floor."""
        old = make_ohlcv(_FIRST - timedelta(days=2), 2)
        for symbol, timeframe, feed in (
            ("TEST", "1Day", "iex"), ("TEST", "5Min", "sip"), ("TESTA", "1Day", "iex"),
        ):
            fetcher._write_cache(old, symbol, timeframe, "all", old.index[0], old.index[-1], feed)
        first_observation = _FIRST - timedelta(hours=1)
        cache_identity.observe_assets(
            tmp_cache_dir, {"TEST": _OLD, "TESTA": _OTHER}, set(), first_observation,
        )
        cache_identity.observe_assets(
            tmp_cache_dir, {"TEST": _NEW, "TESTA": _OTHER}, set(), _FIRST,
        )
        assert set(cache_identity.pending_identities(tmp_cache_dir)) == {"TEST"}
        old_file = fetcher._cache_path("TEST", "1Day", "all", "iex")
        assert old_file.is_file()
        with pytest.raises(cache_identity.CacheIdentityError, match="asset ID changed"):
            fetcher.read_cached_parquet(old_file, tmp_cache_dir, "TEST")
        api = Mock()
        monkeypatch.setattr(fetcher, "_fetch_bars_api", api)
        for use_cache in (True, False):
            with pytest.raises(cache_identity.CacheIdentityError, match="asset ID changed"):
                fetcher.fetch_symbol(
                    "TEST", _FIRST - timedelta(days=3), _FIRST + timedelta(days=2),
                    use_cache=use_cache,
                )
        api.assert_not_called()

        with pytest.raises(cache_identity.CacheIdentityError, match="now reports"):
            cache_identity.resolve_identity(
                tmp_cache_dir, "TEST", _OLD, _NEW, lambda symbol: _OTHER,
                evidence="listing notice", first_session=_FIRST.date(),
            )
        assert old_file.is_file()

        archive = cache_identity.resolve_identity(
            tmp_cache_dir, "TEST", _OLD, _NEW, lambda symbol: _NEW,
            evidence="listing notice", first_session=_FIRST.date(),
        )
        assert not old_file.exists()
        assert (archive / "iex" / old_file.name).exists()
        assert (archive / "sip" / "TEST_5Min_all.meta.json").exists()
        assert fetcher._cache_path("TESTA", "1Day", "all", "iex").exists()
        assert not cache_identity.pending_identities(tmp_cache_dir)

        new = make_ohlcv(_FIRST - timedelta(days=1), 3)
        api.return_value = new
        bars, _ = fetcher.fetch_symbol("TEST", old.index[0], _FIRST + timedelta(days=1), feed="iex")
        assert api.call_args.args[2] == _FIRST
        assert bars.index.tolist() == new.index[1:].tolist()
        assert pd.read_parquet(old_file).index.min() == _FIRST

    def test_verified_same_security_keeps_prior_cache_and_floor(
        self, tmp_cache_dir, make_ohlcv,
    ) -> None:
        """An ID change can preserve the same underlying investment."""
        bars = make_ohlcv(_FIRST, 2)
        fetcher._write_cache(bars, "TEST", "1Day", "all", bars.index[0], bars.index[-1], "sip")
        cache_identity.observe_assets(tmp_cache_dir, {"TEST": _OLD}, set(), _FIRST)
        cache_identity.observe_assets(tmp_cache_dir, {"TEST": _NEW}, set(), _FIRST + timedelta(days=1))
        path = fetcher._cache_path("TEST", "1Day", "all", "sip")
        original = path.read_bytes()
        assert cache_identity.resolve_identity(
            tmp_cache_dir, "TEST", _OLD, _NEW, lambda symbol: _NEW,
            evidence="same-security notice", first_session=None,
        ) is None
        assert path.read_bytes() == original
        assert cache_identity.read_identity(tmp_cache_dir, "TEST").asset_id == _NEW
        assert cache_identity.listing_start(tmp_cache_dir, "TEST") is None

    def test_interrupted_archive_stays_blocked_until_retried(
        self, tmp_cache_dir, monkeypatch, make_ohlcv,
    ) -> None:
        """Resume a partial archive without exposing mixed cache files."""
        bars = make_ohlcv(_FIRST, 2)
        for feed in ("iex", "sip"):
            fetcher._write_cache(bars, "TEST", "1Day", "all", bars.index[0], bars.index[-1], feed)
        cache_identity.observe_assets(tmp_cache_dir, {"TEST": _OLD}, set(), _FIRST)
        cache_identity.observe_assets(tmp_cache_dir, {"TEST": _NEW}, set(), _FIRST + timedelta(days=1))
        original_replace = cache_identity.os.replace

        def fail_in_sip(source, destination):
            """Simulate interruption after at least one bar variant is archived."""
            if source.parent.name == "sip":
                raise OSError("interrupted archive")
            original_replace(source, destination)

        def resolve():
            """Retry the same verified resolution."""
            return cache_identity.resolve_identity(
                tmp_cache_dir, "TEST", _OLD, _NEW, lambda symbol: _NEW,
                evidence="listing notice", first_session=_FIRST.date(),
            )

        with monkeypatch.context() as patch:
            patch.setattr(cache_identity.os, "replace", fail_in_sip)
            with pytest.raises(OSError, match="interrupted archive"):
                resolve()
        with pytest.raises(cache_identity.CacheIdentityError):
            cache_identity.listing_start(tmp_cache_dir, "TEST")
        archive = resolve()
        assert len(list(archive.glob("*/*.parquet"))) == 2
        assert cache_identity.listing_start(tmp_cache_dir, "TEST") == _FIRST


class TestCacheIdentityMonitor:
    """The broker catalog is polled independently of bar API requests."""

    def test_startup_cadence_and_watchlist_addition(self, tmp_path, monkeypatch) -> None:
        """Use one catalog request when a check becomes due."""
        watched = {"TEST"}
        catalog = Mock(return_value={"TEST": _OLD, "TESTA": _OTHER})
        monitor = cache_identity.CacheIdentityMonitor(tmp_path, catalog, lambda: watched)
        monitor()
        monitor()
        catalog.assert_called_once()
        watched.add("TESTA")
        monitor()
        assert catalog.call_count == 2
        monkeypatch.setattr(cache_identity.settings, "HISTORICAL_IDENTITY_CHECK_SECONDS", 0)
        catalog.return_value = {"TEST": _NEW}
        monitor()
        assert catalog.call_count == 3
        assert set(cache_identity.pending_identities(tmp_path)) == {"TEST"}
        assert cache_identity.read_identity(tmp_path, "TESTA").asset_id == _OTHER

    def test_catalog_accepts_new_exchange_codes(self) -> None:
        """Read identity fields even when the SDK Asset enum is out of date."""
        client = Mock()
        asset = {"id": _NEW, "symbol": "TEST", "class": "us_equity", "status": "active", "exchange": "TXSE"}
        client.get.side_effect = [[asset], asset]
        broker = AlpacaBroker(client=client)
        assert broker.active_equity_asset_ids() == {"TEST": _NEW}
        client.get.assert_called_with("/assets", {"asset_class": "us_equity", "status": "active"})
        assert broker.current_equity_asset_id("TEST") == _NEW
        client.get.assert_called_with("/assets/TEST")
