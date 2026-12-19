import os
import csv
import json
import time
import logging
import requests
import math
import threading
import config
from datetime import datetime, timedelta
from datetime import date

logger = logging.getLogger(__name__)

# Scrip master (symbol -> security ID) cache
_security_map_cache = None
_security_map_ts = 0
SECURITY_MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"

# Global stop flag so the download loops can be interrupted via /api/stop-download
_stop_requested = False


def set_stop_requested(flag):
    """Request or clear the stop flag."""
    global _stop_requested
    _stop_requested = flag


def is_stop_requested():
    """Check whether a stop has been requested."""
    return _stop_requested


# Phase-confirmation registry: key -> threading.Event
_phase_confirm_events = {}

# Reentrant lock protecting download_state.json (read/modify/write from the
# download thread and from HTTP request threads).
_state_lock = threading.RLock()

# Live heartbeat: updated on every symbol API call so the UI can show that the
# download thread is alive and progressing.
_last_activity_ts = 0.0
_last_symbol = None
_waiting_phase = None
_heartbeat_lock = threading.Lock()


def update_heartbeat(symbol=None):
    """Record that the download loop is alive and working on ``symbol``."""
    global _last_activity_ts, _last_symbol
    with _heartbeat_lock:
        _last_activity_ts = time.time()
        if symbol is not None:
            _last_symbol = symbol


def reset_heartbeat():
    """Clear the heartbeat when a new download run starts."""
    global _last_activity_ts, _last_symbol, _waiting_phase
    with _heartbeat_lock:
        _last_activity_ts = 0.0
        _last_symbol = None
        _waiting_phase = None


def set_waiting_phase(phase_key):
    """Mark the loop as paused waiting for the user to confirm a phase."""
    global _waiting_phase
    with _heartbeat_lock:
        _waiting_phase = phase_key


def get_heartbeat(running=True):
    """Return live activity info for the UI."""
    with _heartbeat_lock:
        ts = _last_activity_ts
        symbol = _last_symbol
        waiting = _waiting_phase
    if not running or not ts:
        return {"state": "idle", "last_activity": None, "seconds_ago": None,
                "symbol": None, "phase": None}
    ago = round(time.time() - ts, 1)
    if waiting:
        state = "waiting"
    else:
        state = "active" if ago <= 60 else "stalled"
    return {
        "state": state,
        "last_activity": datetime.fromtimestamp(ts).isoformat(),
        "seconds_ago": ago,
        "symbol": symbol,
        "phase": waiting,
    }


def request_phase_confirm(phase_key):
    """Register a phase for download confirmation and ensure its event exists."""
    if phase_key not in _phase_confirm_events:
        _phase_confirm_events[phase_key] = threading.Event()
    return _phase_confirm_events[phase_key]


def confirm_phase_download(phase_key):
    """Mark a phase as downloaded by the user (via /api/confirm-phase/<kind>/<n>)."""
    event = _phase_confirm_events.get(phase_key)
    if event is not None:
        event.set()
    state_path = os.path.join(config.PHASES_DIR, "download_state.json")
    with _state_lock:
        if os.path.exists(state_path):
            try:
                with open(state_path, "r") as f:
                    state = json.load(f)
            except Exception:
                state = {}
        else:
            state = {}
        confirmed = state.setdefault("confirmed", [])
        if phase_key not in confirmed:
            confirmed.append(phase_key)
        state["confirmed"] = confirmed
        os.makedirs(config.PHASES_DIR, exist_ok=True)
        with open(state_path, "w") as f:
            json.dump(state, f, default=str)


def wait_for_phase_confirmation(phase_key):
    """Block until the phase is confirmed by the user or a stop is requested."""
    event = _phase_confirm_events.get(phase_key)
    if event is None:
        request_phase_confirm(phase_key)
        event = _phase_confirm_events[phase_key]
    while not event.is_set():
        if is_stop_requested():
            break
        event.wait(0.5)


def save_access_token(token):
    """Persist a newly generated access token to the app's .env file."""
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    with open(env_path, "r", encoding="utf-8") as f:
        lines = f.readlines()

    updated = False
    out = []
    for line in lines:
        if line.strip().startswith("DHAN_ACCESS_TOKEN="):
            out.append(f"DHAN_ACCESS_TOKEN={token}\n")
            updated = True
        else:
            out.append(line)
    if not updated:
        out.append(f"DHAN_ACCESS_TOKEN={token}\n")

    tmp_path = env_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.writelines(out)
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, env_path)


def _flatten_phase_rows(phase_data):
    """Convert Dhan's columnar response into flat CSV rows."""
    rows = []
    for entry in phase_data:
        symbol = entry.get("symbol", "")
        if "error" in entry:
            rows.append({"symbol": symbol, "error": str(entry["error"])})
            continue
        data = entry.get("data")
        if isinstance(data, dict):
            arrays = {k: v for k, v in data.items() if isinstance(v, list)}
            if arrays:
                count = max(len(v) for v in arrays.values())
                for i in range(count):
                    row = {"symbol": symbol}
                    for key, values in arrays.items():
                        row[key] = values[i] if i < len(values) else ""
                    for key, value in data.items():
                        if not isinstance(value, list):
                            row[key] = value
                    if "timestamp" in row:
                        try:
                            row["date"] = datetime.fromtimestamp(
                                float(row["timestamp"])).strftime("%Y-%m-%d %H:%M:%S")
                        except (ValueError, TypeError, OSError):
                            row["date"] = ""
                    rows.append(row)
                continue
            row = {"symbol": symbol}
            for key, value in data.items():
                row[key] = json.dumps(value) if isinstance(value, (list, dict)) else value
            rows.append(row)
        elif isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    row = {"symbol": symbol}
                    row.update(item)
                    rows.append(row)
                else:
                    rows.append({"symbol": symbol, "value": item})
        else:
            rows.append({"symbol": symbol, "data": data})
    return rows


def write_phase_csv(phase_data, path):
    """Write a phase's data to disk as CSV (one row per candle)."""
    rows = _flatten_phase_rows(phase_data)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fields = []
    for row in rows:
        for key in row:
            if key not in fields:
                fields.append(key)
    if not fields:
        fields = ["symbol"]
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


# Phase sizes used when chunking symbols into phases
EQUITY_PHASE_SIZE = 50
EXPIRY_PHASE_SIZE = 30


class DhanClient:
    """Client for Dhan API historical data download."""

    def __init__(self, client_id, client_secret, access_token, base_url="https://api.dhan.co"):
        self.client_id = client_id
        self.client_secret = client_secret
        self.access_token = access_token
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        # Dhan requires these headers on every API request (not Bearer auth).
        self.session.headers.update({
            "access-token": access_token,
            "client-id": client_id,
            "Content-Type": "application/json",
            "Accept": "application/json",
        })

    def _request(self, method, endpoint, **kwargs):
        """Make API request with error handling."""
        url = f"{self.base_url}{endpoint}"
        try:
            response = self.session.request(method, url, timeout=30, **kwargs)
            response.raise_for_status()
            return response.json()
        except requests.exceptions.RequestException as e:
            logger.error(f"API request failed: {e}")
            raise

    def generate_access_token(self, pin, totp):
        """Generate a fresh Dhan access token using the account PIN and TOTP.

        PIN/TOTP are used only for this request and are never persisted or logged.
        """
        url = "https://auth.dhan.co/app/generateAccessToken"
        params = {
            "dhanClientId": self.client_id,
            "pin": pin,
            "totp": totp,
        }
        try:
            # Use a plain request: the API session carries the old token, which
            # the auth endpoint must not receive.
            response = requests.post(url, params=params, timeout=30)
            result = response.json()
        except (requests.exceptions.RequestException, ValueError) as e:
            raise RuntimeError(f"Could not contact Dhan token service: {e}") from e

        if response.status_code != 200:
            message = result.get("errorMessage") or result.get("remarks") or str(result)
            raise RuntimeError(f"Dhan rejected the PIN/TOTP: {message}")

        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        token = (result.get("accessToken") or result.get("access_token")
                 or data.get("accessToken") or data.get("access_token"))
        if not token:
            raise RuntimeError(f"Dhan did not return an access token: {str(result)[:200]}")

        self.access_token = token
        self.session.headers.update({
            "access-token": token,
            "client-id": self.client_id,
        })
        return token

    def verify_access_token(self):
        """Return (is_valid, message) by calling Dhan's /profile endpoint."""
        try:
            response = self.session.get(f"{self.base_url}/profile", timeout=30)
        except requests.exceptions.RequestException as e:
            return False, f"Could not reach Dhan: {e}"
        if response.status_code == 200:
            return True, "Token is valid"
        try:
            result = response.json()
            message = result.get("errorMessage") or result.get("errorCode") or str(result)
        except ValueError:
            message = response.text[:200]
        return False, str(message)

    @staticmethod
    def _check_api_result(result):
        """Raise if Dhan returned a failure status with HTTP 200."""
        if isinstance(result, dict) and str(result.get("status", "")).lower() == "failure":
            remarks = result.get("remarks") or {}
            detail = remarks.get("error_message") if isinstance(remarks, dict) else remarks
            raise RuntimeError(f"Dhan API error: {detail or remarks}")

    def _security_map(self):
        """Return {trading symbol: security ID} for NSE_EQ equities.

        Dhan publishes the scrip master as a public CSV. It is cached on disk
        for a day so the app does not download it on every request.
        """
        global _security_map_cache, _security_map_ts
        if _security_map_cache is not None and time.time() - _security_map_ts < 86400:
            return _security_map_cache

        path = os.path.join(os.path.dirname(os.path.abspath(config.__file__)),
                            "data", "security_master.csv")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if not os.path.exists(path) or time.time() - os.path.getmtime(path) > 86400:
            response = requests.get(SECURITY_MASTER_URL, timeout=60)
            response.raise_for_status()
            with open(path, "wb") as f:
                f.write(response.content)

        mapping = {}
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if (row.get("SEM_EXM_EXCH_ID") == "NSE"
                        and row.get("SEM_SEGMENT") == "E"
                        and row.get("SEM_INSTRUMENT_NAME") == "EQUITY"
                        and row.get("SEM_SERIES") == "EQ"):
                    symbol = (row.get("SEM_TRADING_SYMBOL") or "").strip()
                    security_id = (row.get("SEM_SMST_SECURITY_ID") or "").strip()
                    # Exclude exchange test scrips (e.g. 101NSETEST).
                    if (symbol and security_id and "TEST" not in symbol
                            and symbol not in mapping):
                        mapping[symbol] = security_id

        _security_map_cache = mapping
        _security_map_ts = time.time()
        logger.info(f"Loaded {len(mapping)} NSE_EQ symbols from scrip master")
        return mapping

    def _security_id(self, symbol):
        mapping = self._security_map()
        if symbol not in mapping:
            raise ValueError(f"No NSE_EQ security ID found for symbol '{symbol}'")
        return mapping[symbol]

    def get_equity_symbols(self):
        """All configured symbols, or every NSE_EQ symbol from the scrip master."""
        if config.EQUITY_SYMBOLS:
            return config.EQUITY_SYMBOLS
        return sorted(self._security_map().keys())

    def download_historical_data(self, symbol, from_date, to_date, timeframe="1minute"):
        """Download daily OHLC candles for a symbol over the given date range."""
        payload = {
            "securityId": self._security_id(symbol),
            "exchangeSegment": "NSE_EQ",
            "instrument": "EQUITY",
            "expiryCode": 0,
            "oi": False,
            "fromDate": from_date,
            "toDate": to_date,
            "dhanClientId": self.client_id,
        }
        try:
            result = self._request("POST", "/charts/historical", json=payload)
            self._check_api_result(result)
            return result
        finally:
            # Applies to failures too, so a bad token cannot burn through all
            # symbols in a few seconds.
            time.sleep(config.REQUEST_DELAY)

    def download_rolling_expiry_data(self, symbol, expiry_date, timeframe="1minute"):
        """Download 1-minute rolling expired-options candles for the 5-year range.

        Uses Dhan's /charts/rollingoption API. The underlying equity's security
        ID is used with the weekly ATM CALL option chain. If Dhan rejects the
        requested range for a symbol, the error is recorded in that phase file.
        """
        payload = {
            "securityId": self._security_id(symbol),
            "exchangeSegment": "NSE_FNO",
            "instrument": "OPTSTK",
            "expiryFlag": "WEEK",
            "expiryCode": 0,
            "strike": "ATM",
            "drvOptionType": "CALL",
            "requiredData": ["open", "high", "low", "close", "volume", "oi", "spot"],
            "fromDate": config.START_DATE,
            "toDate": config.END_DATE,
            "interval": 1,
            "dhanClientId": self.client_id,
        }
        try:
            result = self._request("POST", "/charts/rollingoption", json=payload)
            self._check_api_result(result)
            return result
        finally:
            time.sleep(config.REQUEST_DELAY)

    def _symbols_or_default(self, symbols):
        """Resolve symbol list: explicit, config, or error."""
        if symbols is not None:
            return symbols
        try:
            return self.get_equity_symbols()
        except NotImplementedError:
            return config.EQUITY_SYMBOLS

    def download_5year_equity_1min(self, symbols=None, progress_callback=None):
        """Download 5 years of 1-minute equity data for all symbols in phases."""
        symbols = self._symbols_or_default(symbols)
        total_symbols = len(symbols)
        start_date = config.START_DATE
        end_date = config.END_DATE

        logger.info(f"Starting 5-year equity download for {total_symbols} symbols")
        logger.info(f"Date range: {start_date} to {end_date}")

        phase_index = 0
        downloaded_symbols = []
        confirmed = set(self.get_download_state().get("confirmed") or [])

        # Process in chunks/phases
        phase_size = EQUITY_PHASE_SIZE

        for i in range(0, total_symbols, phase_size):
            if is_stop_requested():
                break
            phase_symbols = symbols[i:i + phase_size]
            phase_index += 1

            phase_key = f"equity_{phase_index}"
            if phase_key in confirmed:
                logger.info(f"Skipping already confirmed {phase_key}")
                downloaded_symbols.extend(phase_symbols)
                continue

            phase_data = []
            for idx, symbol in enumerate(phase_symbols):
                if is_stop_requested():
                    break
                update_heartbeat(symbol)
                try:
                    data = self.download_historical_data(
                        symbol, start_date, end_date, config.TIMEFRAME
                    )
                    phase_data.append({"symbol": symbol, "data": data})
                    downloaded_symbols.append(symbol)

                    if progress_callback:
                        progress_callback(
                            phase_index,
                            (i + idx + 1),
                            total_symbols,
                            symbol,
                        )
                except Exception as e:
                    logger.warning(f"Failed to download data for {symbol}: {e}")
                    phase_data.append({"symbol": symbol, "error": str(e)})

            # Save phase data to disk
            phase_path = os.path.join(config.PHASES_DIR, f"phase_{phase_index}.csv")
            os.makedirs(config.PHASES_DIR, exist_ok=True)
            write_phase_csv(phase_data, phase_path)
            update_heartbeat()

            # Wait for user confirmation that this phase's file was downloaded
            request_phase_confirm(phase_key)
            set_waiting_phase(phase_key)
            wait_for_phase_confirmation(phase_key)
            set_waiting_phase(None)

            # Update state
            self._update_download_state(phase_index, len(downloaded_symbols), total_symbols)

            if progress_callback:
                progress_callback(
                    phase_index,
                    len(downloaded_symbols),
                    total_symbols,
                    None,
                    completed=True,
                )

        logger.info(f"5-year equity download complete: {len(downloaded_symbols)} symbols processed")
        return len(downloaded_symbols)

    def download_5year_rolling_expiry(self, symbols=None, progress_callback=None):
        """Download 5 years of rolling expiry data in phases."""
        symbols = self._symbols_or_default(symbols)
        total_symbols = len(symbols)
        end_date = config.END_DATE

        logger.info(f"Starting 5-year rolling expiry download for {total_symbols} symbols")

        phase_index = 0
        downloaded_symbols = []
        confirmed = set(self.get_download_state().get("confirmed") or [])

        phase_size = EXPIRY_PHASE_SIZE

        for i in range(0, total_symbols, phase_size):
            if is_stop_requested():
                break
            phase_symbols = symbols[i:i + phase_size]
            phase_index += 1

            phase_key = f"expiry_{phase_index}"
            if phase_key in confirmed:
                logger.info(f"Skipping already confirmed {phase_key}")
                downloaded_symbols.extend(phase_symbols)
                continue

            phase_data = []
            for idx, symbol in enumerate(phase_symbols):
                if is_stop_requested():
                    break
                update_heartbeat(symbol)
                try:
                    data = self.download_rolling_expiry_data(
                        symbol, end_date, config.TIMEFRAME
                    )
                    phase_data.append({"symbol": symbol, "data": data})
                    downloaded_symbols.append(symbol)

                    if progress_callback:
                        progress_callback(
                            phase_index,
                            (i + idx + 1),
                            total_symbols,
                            symbol,
                        )
                except Exception as e:
                    logger.warning(f"Failed to download rolling expiry for {symbol}: {e}")
                    phase_data.append({"symbol": symbol, "error": str(e)})

            # Save phase data
            phase_path = os.path.join(config.PHASES_DIR, f"expiry_phase_{phase_index}.csv")
            os.makedirs(config.PHASES_DIR, exist_ok=True)
            write_phase_csv(phase_data, phase_path)
            update_heartbeat()

            # Wait for user confirmation that this phase's file was downloaded
            request_phase_confirm(phase_key)
            set_waiting_phase(phase_key)
            wait_for_phase_confirmation(phase_key)
            set_waiting_phase(None)

            self._update_download_state(f"expiry_{phase_index}", len(downloaded_symbols), total_symbols)

            if progress_callback:
                progress_callback(
                    phase_index,
                    len(downloaded_symbols),
                    total_symbols,
                    None,
                    completed=True,
                )

        logger.info(f"5-year rolling expiry download complete: {len(downloaded_symbols)} symbols")
        return len(downloaded_symbols)

    def _update_download_state(self, phase_number, downloaded_count, total_count, running=False):
        """Persist download state, preserving the confirmed-phase list."""
        state_path = os.path.join(config.PHASES_DIR, "download_state.json")
        with _state_lock:
            try:
                current = self.get_download_state()
            except Exception:
                current = {}
            # Copy the existing state so "confirmed" and other fields survive.
            state = dict(current)
            state.update({
                "current_phase": phase_number if isinstance(phase_number, int)
                else int(phase_number.split("_")[-1]) if "_" in str(phase_number) else 0,
                "downloaded_count": downloaded_count,
                "total_count": total_count,
                "timestamp": datetime.now().isoformat(),
                "running": running,
            })
            state.setdefault("confirmed", [])
            os.makedirs(config.PHASES_DIR, exist_ok=True)
            with open(state_path, "w") as f:
                json.dump(state, f, default=str)

    def get_download_state(self):
        """Get current download progress state."""
        state_path = os.path.join(config.PHASES_DIR, "download_state.json")
        with _state_lock:
            if os.path.exists(state_path):
                try:
                    with open(state_path, "r") as f:
                        return json.load(f)
                except Exception:
                    pass
        return {"current_phase": 0, "downloaded_count": 0, "total_count": 0,
                "confirmed": [], "running": False}
