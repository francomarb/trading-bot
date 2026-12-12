"""Review and resolve Alpaca asset ID changes in the historical cache."""

from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
from uuid import UUID

from loguru import logger

from data import cache_identity, fetcher
from execution.broker import AlpacaBroker


def main() -> int:
    """Scan the asset catalog, list pending reviews, or record a resolution."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("scan", help="compare cached tickers with Alpaca's active catalog")
    commands.add_parser("pending", help="list tickers awaiting investigation")
    resolve = commands.add_parser("resolve", help="record a verified review result")
    resolve.add_argument("symbol")
    resolve.add_argument("--previous-asset-id", type=UUID, required=True, help="accepted Alpaca ID")
    resolve.add_argument("--asset-id", type=UUID, required=True, help="pending Alpaca ID")
    resolve.add_argument("--evidence", required=True, help="exchange notice or other verification source")
    decision = resolve.add_mutually_exclusive_group(required=True)
    decision.add_argument(
        "--same-security", action="store_true", help="retain history after verifying continuity",
    )
    decision.add_argument(
        "--listing-date", type=date.fromisoformat,
        help="verified first trading session for a different security (YYYY-MM-DD)",
    )
    args = parser.parse_args()
    root = fetcher.CACHE_DIR
    try:
        if args.command == "scan":
            checked_at = datetime.now(timezone.utc)
            assets = AlpacaBroker().active_equity_asset_ids()
            cache_identity.observe_assets(root, assets, set(), checked_at)
            print(f"Checked historical caches against {len(assets)} active US equity assets.")
        if args.command == "resolve":
            symbol = args.symbol.upper()
            archive = cache_identity.resolve_identity(
                root, symbol, str(args.previous_asset_id), str(args.asset_id),
                AlpacaBroker().current_equity_asset_id,
                evidence=args.evidence, first_session=args.listing_date,
            )
            if archive:
                print(f"{symbol}: archived previous cache at {archive}. Next fetch rebuilds it.")
            else:
                print(f"{symbol}: verified continuation. Existing history retained.")
            return 0
        pending = cache_identity.pending_identities(root)
        if not pending:
            print("No pending historical cache identity reviews.")
        for symbol, state in pending.items():
            print(f"{symbol}: cached {state.asset_id} → reported {state.pending_asset_id}")
        return 0
    except Exception as exc:
        logger.error(f"Historical cache identity command failed: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
