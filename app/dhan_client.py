import os
import json
import logging
import requests
import math
import threading
import config
from datetime import datetime
from datetime import date

logger = logging.getLogger(__name__)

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
    if os.path.exists(state_path):
        try:
            with open(state_path, "r") as f:
                state = json.load(f)
        except Exception:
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

        token = result.get("accessToken") or result.get("access_token")
        if not token:
            raise RuntimeError("Dhan did not return an access token")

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

    def get_equity_symbols(self):
        """Get list of all equity stock symbols.
        NOTE: Placeholder — implement based on Dhan API documentation.
        """
        raise NotImplementedError("Implement get_equity_symbols based on Dhan API docs")

    def download_historical_data(self, symbol, from_date, to_date, timeframe="1minute"):
        """Download historical OHLC data for a symbol.
        NOTE: Placeholder — implement based on Dhan API documentation.
        """
        endpoint = "/v1/historical"
        params = {
            "symbol": symbol,
            "date_from": from_date,
            "date_to": to_date,
            "timeframe": timeframe,
        }
        result = self._request("GET", endpoint, params=params)
        return result

    def download_rolling_expiry_data(self, symbol, expiry_date, timeframe="1minute"):
        """Download rolling expiry data for a symbol.
        NOTE: Placeholder — implement based on Dhan API documentation.
        """
        endpoint = "/v1/rolling-expiry"
        params = {
            "symbol": symbol,
            "expiry_date": expiry_date,
            "timeframe": timeframe,
        }
        result = self._request("GET", endpoint, params=params)
        return result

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

        # Process in chunks/phases
        phase_size = 50

        for i in range(0, total_symbols, phase_size):
            if is_stop_requested():
                break
            phase_symbols = symbols[i:i + phase_size]
            phase_index += 1

            phase_data = []
            for idx, symbol in enumerate(phase_symbols):
                if is_stop_requested():
                    break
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
            phase_path = os.path.join(config.PHASES_DIR, f"phase_{phase_index}.json")
            os.makedirs(config.PHASES_DIR, exist_ok=True)
            with open(phase_path, "w") as f:
                json.dump(phase_data, f, default=str)

            # Wait for user confirmation that this phase's file was downloaded
            phase_key = f"equity_{phase_index}"
            request_phase_confirm(phase_key)
            wait_for_phase_confirmation(phase_key)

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

        phase_size = 30

        for i in range(0, total_symbols, phase_size):
            if is_stop_requested():
                break
            phase_symbols = symbols[i:i + phase_size]
            phase_index += 1

            phase_data = []
            for idx, symbol in enumerate(phase_symbols):
                if is_stop_requested():
                    break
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
            phase_path = os.path.join(config.PHASES_DIR, f"expiry_phase_{phase_index}.json")
            os.makedirs(config.PHASES_DIR, exist_ok=True)
            with open(phase_path, "w") as f:
                json.dump(phase_data, f, default=str)

            # Wait for user confirmation that this phase's file was downloaded
            phase_key = f"expiry_{phase_index}"
            request_phase_confirm(phase_key)
            wait_for_phase_confirmation(phase_key)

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
        """Persist download state for phase-based linking."""
        state_path = os.path.join(config.PHASES_DIR, "download_state.json")
        try:
            current = self.get_download_state()
        except Exception:
            current = {"current_phase": 0, "downloaded_count": 0, "total_count": 0}
        state = {
            "current_phase": phase_number if isinstance(phase_number, int) else int(phase_number.split("_")[-1]) if "_" in str(phase_number) else 0,
            "downloaded_count": downloaded_count,
            "total_count": total_count,
            "timestamp": datetime.now().isoformat(),
            "running": running,
        }
        os.makedirs(config.PHASES_DIR, exist_ok=True)
        with open(state_path, "w") as f:
            json.dump(state, f, default=str)

    def get_download_state(self):
        """Get current download progress state."""
        state_path = os.path.join(config.PHASES_DIR, "download_state.json")
        if os.path.exists(state_path):
            with open(state_path, "r") as f:
                return json.load(f)
        return {"current_phase": 0, "downloaded_count": 0, "total_count": 0, "running": False}
