"""Build the tradable NSE equity universe from Dhan's detailed security master.

The detailed master is the authoritative source for security IDs and for which
underlyings actually have futures and options listed. It replaces any hardcoded
symbol/ID assumptions. The compact master remains supported for backward
compatibility.
"""

import csv
import json
import logging
import os
import time

import requests

import config

logger = logging.getLogger(__name__)

DETAILED_MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master-detailed.csv"
DETAILED_MASTER_NAME = "security_master_detailed.csv"
CACHE_TTL_SECONDS = 86400


def _detailed_master_path():
    return os.path.join(os.path.dirname(os.path.abspath(config.__file__)),
                        "data", DETAILED_MASTER_NAME)


def _load_detailed_master(force_refresh=False):
    """Download and cache Dhan's detailed security master CSV."""
    path = _detailed_master_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fresh = (not force_refresh and os.path.exists(path)
             and time.time() - os.path.getmtime(path) < CACHE_TTL_SECONDS)
    if not fresh:
        logger.info("Downloading Dhan detailed security master")
        response = requests.get(DETAILED_MASTER_URL, timeout=120)
        response.raise_for_status()
        tmp_path = path + ".tmp"
        with open(tmp_path, "wb") as f:
            f.write(response.content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    return path


def _rows(path):
    with open(path, "r", newline="", encoding="utf-8", errors="replace") as f:
        for row in csv.DictReader(f):
            yield row


def build_fo_universe(force_refresh=False):
    """Return the matched universe derived from the detailed master.

    Result is a dict with:
      equities: {security_id: symbol} for NSE/EQ equities
      futures: set of underlying security IDs with FUTSTK contracts
      options: set of underlying security IDs with OPTSTK contracts
      matched: [{symbol, security_id, has_futures, has_options}] for equities
               that have both futures and options
    """
    path = _load_detailed_master(force_refresh)
    equities = {}
    futures = set()
    options = set()
    for row in _rows(path):
        if (row.get("EXCH_ID") or "").strip().upper() != "NSE":
            continue
        instrument = (row.get("INSTRUMENT") or "").strip().upper()
        if instrument == "EQUITY" and (row.get("SERIES") or "").strip().upper() == "EQ":
            sid = (row.get("SECURITY_ID") or "").strip()
            # Detailed master has no separate trading-symbol field: the short
            # ticker is held in UNDERLYING_SYMBOL for equities in current data.
            symbol = ((row.get("UNDERLYING_SYMBOL") or "").strip()
                      or (row.get("SYMBOL_NAME") or "").strip()
                      or (row.get("DISPLAY_NAME") or "").strip())
            if sid and symbol and "TEST" not in symbol.upper():
                equities[sid] = symbol
        elif instrument == "FUTSTK":
            underlying = (row.get("UNDERLYING_SECURITY_ID") or "").strip()
            if underlying:
                futures.add(underlying)
        elif instrument == "OPTSTK":
            underlying = (row.get("UNDERLYING_SECURITY_ID") or "").strip()
            if underlying:
                options.add(underlying)

    both = futures & options
    matched = []
    for sid, symbol in sorted(equities.items(), key=lambda item: item[1]):
        if sid in both:
            matched.append({
                "symbol": symbol,
                "security_id": sid,
                "has_futures": True,
                "has_options": True,
            })
    logger.info("F&O universe: %s NSE EQ equities, %s with both futures and options",
                len(equities), len(matched))
    return {
        "equities": equities,
        "futures": futures,
        "options": options,
        "matched": matched,
        "source": DETAILED_MASTER_URL,
    }


def matched_symbols(force_refresh=False):
    """Symbols from the detailed master that have both FUTSTK and OPTSTK."""
    return [item["symbol"] for item in build_fo_universe(force_refresh)["matched"]]


def security_ids(force_refresh=False):
    """Return {symbol: security_id} for the matched F&O universe."""
    return {item["symbol"]: item["security_id"]
            for item in build_fo_universe(force_refresh)["matched"]}


def save_universe_snapshot(universe, output_dir=None):
    """Persist a JSON snapshot of the matched universe for inspection."""
    output_dir = output_dir or config.PHASES_DIR
    os.makedirs(output_dir, exist_ok=True)
    path = os.path.join(output_dir, "fo_universe.json")
    snapshot = {
        "source": universe["source"],
        "equity_count": len(universe["equities"]),
        "futures_count": len(universe["futures"]),
        "options_count": len(universe["options"]),
        "matched_count": len(universe["matched"]),
        "matched": universe["matched"],
    }
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)
    return path
