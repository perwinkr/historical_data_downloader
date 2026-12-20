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


# Reentrant lock protecting download_state.json (read/modify/write from the
# download thread and from HTTP request threads).
_state_lock = threading.RLock()

# Live heartbeat: updated on every symbol API call so the UI can show that the
# download thread is alive and progressing.
_last_activity_ts = 0.0
_last_symbol = None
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
    global _last_activity_ts, _last_symbol
    with _heartbeat_lock:
        _last_activity_ts = 0.0
        _last_symbol = None


def get_heartbeat(running=True):
    """Return live activity info for the UI."""
    with _heartbeat_lock:
        ts = _last_activity_ts
        symbol = _last_symbol
    if not running or not ts:
        return {"state": "idle", "last_activity": None, "seconds_ago": None,
                "symbol": None}
    ago = round(time.time() - ts, 1)
    return {
        "state": "active" if ago <= 60 else "stalled",
        "last_activity": datetime.fromtimestamp(ts).isoformat(),
        "seconds_ago": ago,
        "symbol": symbol,
    }


def confirm_phase_download(phase_key):
    """Record optional user acknowledgment of a downloaded phase."""
    state_path = os.path.join(config.PHASES_DIR, "download_state.json")
    with _state_lock:
        if os.path.exists(state_path):
            try:
                with open(state_path, "r", encoding="utf-8") as f:
                    state = json.load(f)
            except Exception:
                state = {}
        else:
            state = {}
        confirmed = state.setdefault("confirmed", [])
        if phase_key not in confirmed:
            confirmed.append(phase_key)
        os.makedirs(config.PHASES_DIR, exist_ok=True)
        tmp_path = state_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(state, f, default=str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, state_path)


def save_env_values(values):
    """Atomically save app settings with owner-only permissions."""
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except FileNotFoundError:
        lines = []
    if lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += "\n"

    normalized = {str(key): str(value).replace("\n", "").replace("\r", "")
                  for key, value in values.items()}
    updated = set()
    out = []
    for line in lines:
        key, separator, _ = line.partition("=")
        if separator and key in normalized:
            if key not in updated:
                out.append(f"{key}={normalized[key]}\n")
                updated.add(key)
        else:
            out.append(line)
    for key, value in normalized.items():
        if key not in updated:
            out.append(f"{key}={value}\n")

    tmp_path = env_path + ".tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.writelines(out)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, env_path)


def save_access_token(token):
    """Persist a newly generated access token to the app's .env file."""
    save_env_values({"DHAN_ACCESS_TOKEN": token})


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


def load_phase_checkpoint(path):
    """Load the latest saved result for each symbol from a JSONL checkpoint."""
    records = {}
    if not os.path.exists(path):
        return records
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            try:
                entry = json.loads(line)
                if isinstance(entry, dict) and entry.get("symbol"):
                    records[entry["symbol"]] = entry
            except (json.JSONDecodeError, TypeError):
                # Ignore a truncated final line after an abrupt process stop.
                continue
    return records


def append_phase_checkpoint(path, entry):
    """Durably append one symbol result to its restart checkpoint."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, default=str) + "\n")
        f.flush()
        os.fsync(f.fileno())


def validate_export_file(path, kind):
    """Validate a completed CSV export before it is offered for download.

    Returns (is_valid, report). A file must have the required columns, at least
    one data row, no error rows, finite OHLCV/OI values, high >= low, readable
    dates, and numeric timestamps. Invalid files are never published as valid.
    """
    report = {"filename": os.path.basename(path), "rows": 0, "issues": []}
    try:
        with open(path, "r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            fields = reader.fieldnames or []
            report["columns"] = fields
            required = {"symbol", "timestamp"}
            if kind == "equity_daily":
                required |= {"open", "high", "low", "close", "volume"}
            elif kind == "equity_1m":
                required |= {"open", "high", "low", "close", "volume", "open_interest"}
            elif kind == "rolling_options_1m_oi":
                required |= {"open", "high", "low", "close", "volume", "oi",
                             "iv", "strike", "spot", "option_side"}
            missing = sorted(required - set(fields))
            if missing:
                report["issues"].append("missing_columns:" + ",".join(missing))
            numeric = [c for c in ("open", "high", "low", "close", "volume",
                                   "open_interest", "oi", "iv", "strike", "spot",
                                   "timestamp") if c in fields]
            for row in reader:
                report["rows"] += 1
                if row.get("error"):
                    report["issues"].append("error_row:" + str(row["error"])[:80])
                    break
                if not (row.get("symbol") or "").strip():
                    report["issues"].append("empty_symbol")
                    break
                for col in numeric:
                    value = (row.get(col) or "").strip()
                    if value == "":
                        continue
                    try:
                        number = float(value)
                    except ValueError:
                        report["issues"].append(f"non_numeric:{col}")
                        break
                    if number != number or number in (float("inf"), float("-inf")):
                        report["issues"].append(f"non_finite:{col}")
                        break
                if row.get("date"):
                    try:
                        datetime.strptime(str(row["date"])[:19], "%Y-%m-%d %H:%M:%S")
                    except ValueError:
                        report["issues"].append("bad_date")
                if "high" in fields and "low" in fields:
                    try:
                        if float(row["high"] or 0) < float(row["low"] or 0):
                            report["issues"].append("high_below_low")
                    except (ValueError, TypeError):
                        pass
                if len(report["issues"]) >= 5:
                    break
            if report["rows"] == 0:
                report["issues"].append("empty_file")
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        report["issues"].append("read_error:" + type(exc).__name__)
    report["valid"] = not report["issues"]
    return report["valid"], report


def verify_resume_point(state, symbols, phase_size, kind):
    """Confirm a fresh run can resume where a stopped run left off.

    Returns (ok, report) with the exact expected window/phase/symbol and the
    persisted progress fields that must be honored.
    """
    expected_index = max(0, int(state.get("downloaded_count", 0) or 0))
    expected_symbol = symbols[expected_index] if expected_index < len(symbols) else None
    completed = set(state.get("completed_phases") or [])
    # Only count finish flags for phases in the current symbol list; stale
    # flags from an older run must not falsely prove that this run resumed.
    active_prefix = f"{kind}_phase_"
    total_phases = (len(symbols) + phase_size - 1) // phase_size
    finished = sum(
        1 for phase in range(1, total_phases + 1)
        if state.get(f"{active_prefix}{phase}_finished") is True
    )
    report = {
        "kind": kind,
        "expected_symbol_index": expected_index + 1,
        "expected_symbol": expected_symbol,
        "completed_phase_count": len(completed),
        "finished_phase_flags": finished,
        "resume_symbol": state.get("current_symbol"),
        "resume_phase": state.get("current_phase"),
        "has_checkpoint_progress": bool(completed or state.get("current_symbol")),
    }
    ok = bool(expected_symbol or completed or state.get("current_symbol"))
    report["ok"] = ok
    return ok, report


def rolling_oi_probe(client, security_id, from_date, to_date):
    """Return (ok, diagnostic) for a one-day rolling-options request."""
    try:
        result = client.download_rolling_expiry_data(security_id, from_date, to_date)
        data = result.get("data") or {}
        if not isinstance(data.get("ce"), dict):
            return False, "missing_ce_data"
        missing = [f for f in client.ROLLING_FIELDS + ["timestamp"]
                   if not isinstance(data["ce"].get(f), list)]
        if missing:
            return False, "missing_fields:" + ",".join(missing)
        return True, "accepted_all_fields"
    except Exception as exc:
        response = getattr(exc, "response", None)
        return False, f"http_{getattr(response, 'status_code', 'transport_error')}"


def build_download_exports(kind, phase_paths, output_dir):
    """Merge completed internal phases into descriptive, size-bounded CSVs."""
    datasets = {
        "equity_daily": {
            "prefix": "NSE_EQ_DAILY_OHLCV",
            "label": "NSE equity · daily OHLCV",
            "timeframe": "Daily",
            "contains_oi": False,
        },
        "equity_1m": {
            "prefix": "NSE_EQ_1MIN_OHLCV_OI",
            "label": "NSE equity · 1-minute OHLCV + OI",
            "timeframe": "1 minute",
            "contains_oi": True,
        },
        "rolling_options_1m_oi": {
            "prefix": "ROLLING_OPTIONS_1MIN_OI",
            "label": "Rolling options · 1-minute OHLCV + OI",
            "timeframe": "1 minute",
            "contains_oi": True,
        },
    }
    if kind not in datasets:
        raise ValueError(f"Unsupported export kind: {kind}")

    metadata = datasets[kind]
    os.makedirs(output_dir, exist_ok=True)
    target_bytes = int(config.EXPORT_TARGET_MB * 1_000_000)
    max_bytes = int(config.EXPORT_MAX_MB * 1_000_000)
    if target_bytes <= 0 or max_bytes <= 0 or target_bytes > max_bytes:
        raise ValueError("Export target/max size settings are invalid")

    outputs = []
    generated_names = set()
    part = 1
    writer = None
    stream = None
    temp_path = None
    rows_in_part = 0
    start_date = None
    end_date = None
    fieldnames = None
    prefix = metadata["prefix"]

    def close_part():
        nonlocal writer, stream, temp_path, rows_in_part, start_date, end_date, part
        if stream is None:
            return
        stream.flush()
        os.fsync(stream.fileno())
        stream.close()
        stream = None
        if rows_in_part:
            filename = (
                f"{prefix}_{start_date or 'unknown'}_{end_date or 'unknown'}_"
                f"part{part:03d}.csv"
            )
            final_path = os.path.join(output_dir, filename)
            os.replace(temp_path, final_path)
            generated_names.add(filename)
            valid, validation = validate_export_file(final_path, kind)
            outputs.append({
                "kind": kind,
                "valid": valid,
                "validation": validation,
                "filename": filename,
                "dataset": metadata["label"],
                "timeframe": metadata["timeframe"],
                "coverage_start": start_date,
                "coverage_end": end_date,
                "contains_oi": metadata["contains_oi"],
                "columns": fieldnames,
                "rows": rows_in_part,
                "size_bytes": os.path.getsize(final_path),
            })
            part += 1
        else:
            try:
                os.remove(temp_path)
            except FileNotFoundError:
                pass
        writer = None
        temp_path = None
        rows_in_part = 0
        start_date = None
        end_date = None

    for phase_path in sorted(phase_paths):
        if not os.path.exists(phase_path):
            continue
        with open(phase_path, "r", newline="", encoding="utf-8") as source:
            reader = csv.DictReader(source)
            if not fieldnames:
                source_fields = reader.fieldnames or []
                preferred = [
                    "symbol", "date", "open", "high", "low", "close",
                    "volume", "open_interest", "oi", "spot", "timestamp",
                ]
                candidate = [name for name in preferred if name in source_fields]
                candidate.extend(name for name in source_fields if name not in candidate and name != "error")
                if any(name in candidate for name in ("open", "close", "volume", "oi")):
                    fieldnames = candidate
            if not fieldnames:
                continue
            for row in reader:
                if row.get("error") or not row.get("symbol"):
                    continue
                if writer is None:
                    temp_path = os.path.join(
                        output_dir, f".{prefix}_part{part:03d}.building"
                    )
                    stream = open(temp_path, "w", newline="", encoding="utf-8")
                    writer = csv.DictWriter(stream, fieldnames=fieldnames, extrasaction="ignore")
                    writer.writeheader()
                row_date = (row.get("date") or "")[:10] or str(row.get("timestamp") or "")[:10]
                if row_date and len(row_date) == 10 and row_date[:4].isdigit():
                    start_date = min(start_date, row_date) if start_date else row_date
                    end_date = max(end_date, row_date) if end_date else row_date
                writer.writerow(row)
                rows_in_part += 1
                if rows_in_part % 256 == 0:
                    stream.flush()
                    if os.path.getsize(temp_path) >= target_bytes:
                        close_part()

    close_part()

    # Remove stale older parts for this dataset only after the new set is ready.
    for name in os.listdir(output_dir):
        if name.startswith(prefix + "_") and name.endswith(".csv") and name not in generated_names:
            try:
                os.remove(os.path.join(output_dir, name))
            except FileNotFoundError:
                pass

    manifest_path = os.path.join(output_dir, "download_manifest.json")
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
    except (OSError, ValueError):
        manifest = []
    manifest = [item for item in manifest if item.get("kind") != kind]
    manifest.extend(outputs)
    tmp_manifest = manifest_path + ".tmp"
    with open(tmp_manifest, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_manifest, manifest_path)
    return outputs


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
        self._auth_lock = threading.RLock()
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
            with self._auth_lock:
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
            # Request exception text can include the PIN/TOTP query string.
            raise RuntimeError(
                f"Could not contact Dhan token service ({type(e).__name__})"
            ) from None

        if response.status_code != 200:
            message = result.get("errorMessage") or result.get("remarks") or str(result)
            raise RuntimeError(f"Dhan rejected the PIN/TOTP: {message}")

        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        token = (result.get("accessToken") or result.get("access_token")
                 or data.get("accessToken") or data.get("access_token"))
        if not token:
            raise RuntimeError(f"Dhan did not return an access token: {str(result)[:200]}")

        with self._auth_lock:
            self.access_token = token
            self.session.headers.update({
                "access-token": token,
                "client-id": self.client_id,
            })
        return token

    def verify_access_token(self):
        """Return (is_valid, message) by calling Dhan's /profile endpoint."""
        try:
            with self._auth_lock:
                response = self.session.get(f"{self.base_url}/profile", timeout=30)
        except requests.exceptions.RequestException as e:
            return False, f"Could not reach Dhan: {type(e).__name__}"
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
        if symbol in mapping:
            return mapping[symbol]
        try:
            import instruments
            ids = instruments.security_ids()
            if symbol in ids:
                return str(ids[symbol])
        except Exception:
            pass
        raise ValueError(f"No NSE_EQ security ID found for symbol '{symbol}'")

    def get_equity_symbols(self):
        """Configured symbols, or the NSE equities that have F&O contracts.

        The matched universe comes from Dhan's detailed security master. If the
        detailed master is unavailable, fall back to all NSE_EQ symbols in the
        compact master so a download can still proceed.
        """
        if config.EQUITY_SYMBOLS:
            return config.EQUITY_SYMBOLS
        if str(os.getenv("FO_UNIVERSE_ONLY", "true")).lower() == "true":
            try:
                import instruments
                matched = instruments.matched_symbols()
                if matched:
                    return matched
                logger.warning("F&O universe empty; falling back to all NSE_EQ symbols")
            except Exception as exc:
                logger.warning("F&O universe unavailable (%s); using compact scrip master",
                               type(exc).__name__)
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
        }
        try:
            result = self._request("POST", "/charts/historical", json=payload)
            self._check_api_result(result)
            return result
        finally:
            # Applies to failures too, so a bad token cannot burn through all
            # symbols in a few seconds.
            time.sleep(config.REQUEST_DELAY)

    def download_intraday_data(self, symbol, from_date, to_date, interval=1, oi=False):
        """Download minute candles (supported dates are requested in 90-day chunks)."""
        payload = {
            "securityId": self._security_id(symbol),
            "exchangeSegment": "NSE_EQ",
            "instrument": "EQUITY",
            "interval": interval,
            "oi": oi,
            "fromDate": from_date,
            "toDate": to_date,
        }
        try:
            result = self._request("POST", "/charts/intraday", json=payload)
            self._check_api_result(result)
            return result
        finally:
            time.sleep(config.REQUEST_DELAY)

    ROLLING_FIELDS = ["open", "high", "low", "close", "volume", "oi",
                      "iv", "strike", "spot"]

    def download_rolling_expiry_data(self, security_id, from_date, to_date,
                                     expiry_flag="MONTH", expiry_code=1,
                                     instrument="OPTIDX", option_type="CALL",
                                     strike="ATM", interval=1, delay=None):
        """Fetch one day of rolling expired-options data with all OI fields.

        Dhan accepts a single day per call; a longer range returns HTTP 400.
        `security_id` is the underlying's Dhan security ID (may be numeric).
        """
        payload = {
            "securityId": str(security_id),
            "exchangeSegment": "NSE_FNO",
            "instrument": instrument,
            "expiryFlag": expiry_flag,
            "expiryCode": expiry_code,
            "strike": strike,
            "drvOptionType": option_type,
            "requiredData": list(self.ROLLING_FIELDS),
            "fromDate": from_date,
            "toDate": to_date,
            "interval": interval,
        }
        try:
            result = self._request("POST", "/charts/rollingoption", json=payload)
            self._check_api_result(result)
            data = result.get("data") if isinstance(result, dict) else None
            if not isinstance(data, dict):
                raise RuntimeError("Rolling-options response has no data object")
            return result
        finally:
            time.sleep(config.REQUEST_DELAY if delay is None else delay)

    def download_rolling_options_range(self, security_id, start_date, end_date,
                                       progress_callback=None, delay=None, **kwargs):
        """Download rolling options day-by-day and validate every field.

        Returns a flat list of rows with symbol, timestamp, date, and all
        requested parameters (oi, iv, strike, spot, OHLC, volume).
        """
        rows = []
        current = datetime.strptime(start_date, "%Y-%m-%d").date()
        end = datetime.strptime(end_date, "%Y-%m-%d").date()
        day = 0
        while current <= end:
            if is_stop_requested():
                break
            day += 1
            day_str = current.isoformat()
            update_heartbeat(f"rolling:{day_str}")
            try:
                result = self.download_rolling_expiry_data(
                    security_id, day_str, day_str, delay=delay, **kwargs
                )
                for side in ("ce", "pe"):
                    payload = (result.get("data") or {}).get(side)
                    if not isinstance(payload, dict):
                        continue
                    missing = [field for field in self.ROLLING_FIELDS + ["timestamp"]
                               if not isinstance(payload.get(field), list)]
                    if missing:
                        raise RuntimeError("missing_fields:" + ",".join(missing))
                    count = min(len(payload[field]) for field in
                                self.ROLLING_FIELDS + ["timestamp"])
                    for i in range(count):
                        row = {"symbol": str(security_id), "option_side": side.upper()}
                        for field in self.ROLLING_FIELDS + ["timestamp"]:
                            row[field] = payload[field][i]
                        try:
                            row["date"] = datetime.fromtimestamp(
                                float(row["timestamp"])).strftime("%Y-%m-%d %H:%M:%S")
                        except (ValueError, TypeError, OSError):
                            row["date"] = ""
                        rows.append(row)
            except Exception as exc:
                logger.warning("Rolling options %s failed: %s", day_str, type(exc).__name__)
            if progress_callback:
                progress_callback(day, (end - current).days + 1, day_str, len(rows))
            current += timedelta(days=1)
            # Throttle below Dhan's per-user rate limit on rollingoption.
            time.sleep(1.5 if delay is None else delay)
        return rows

    def _symbols_or_default(self, symbols):
        """Resolve symbol list: explicit, config, or error."""
        if symbols is not None:
            return symbols
        try:
            return self.get_equity_symbols()
        except NotImplementedError:
            return config.EQUITY_SYMBOLS

    def _dataset_finished(self, kind, symbols, phase_size, phase_path_fn=None):
        total_phases = (len(symbols) + phase_size - 1) // phase_size
        if total_phases <= 0:
            return False
        state = self.get_download_state()
        for phase_index in range(1, total_phases + 1):
            if state.get(f"{kind}_phase_{phase_index}_finished") is not True:
                return False
            if phase_path_fn:
                path = phase_path_fn(phase_index)
                if not os.path.exists(path):
                    return False
                try:
                    with open(path, "r", newline="", encoding="utf-8") as f:
                        if not any(r.get("symbol") and not r.get("error")
                                   for r in csv.DictReader(f)):
                            return False
                except (OSError, csv.Error):
                    return False
        return True

    def _download_phased(self, kind, symbols, phase_size, fetch_symbol, progress_callback=None):
        """Download phases continuously, checkpointing each symbol for resume."""
        total_symbols = len(symbols)
        downloaded_symbols = []
        state = self.get_download_state()
        completed_phases = set(state.get("completed_phases") or [])
        completed_phases.update(state.get("confirmed") or [])
        phase_prefixes = {
            "equity_daily": "phase_",
            "equity_1m": "intraday_phase_",
            "rolling_options_1m_oi": "expiry_phase_",
        }
        if kind not in phase_prefixes and not kind.startswith("equity_1m_w"):
            raise ValueError(f"Unsupported download kind: {kind}")
        if kind.startswith("equity_1m_w"):
            prefix = f"intraday_w{kind.split('_w')[-1]}_phase_"
        else:
            prefix = phase_prefixes[kind]
        internal_dir = config.INTERNAL_DIR
        os.makedirs(internal_dir, exist_ok=True)
        if self._dataset_finished(
            kind, symbols, phase_size,
            lambda n: os.path.join(internal_dir, f"{prefix}{n}.csv"),
        ):
            logger.info("Skipping already complete dataset %s", kind)
            return 0

        for offset in range(0, total_symbols, phase_size):
            if is_stop_requested():
                break
            phase_index = offset // phase_size + 1
            phase_symbols = symbols[offset:offset + phase_size]
            phase_key = f"{kind}_{phase_index}"
            phase_path = os.path.join(internal_dir, f"{prefix}{phase_index}.csv")
            checkpoint_path = os.path.join(
                internal_dir, f"{phase_key}.checkpoint.jsonl"
            )

            if phase_key in completed_phases and os.path.exists(phase_path):
                # A completed phase must contain real rows, not only error rows.
                real_rows = False
                try:
                    with open(phase_path, "r", newline="", encoding="utf-8") as f:
                        for row in csv.DictReader(f):
                            if row.get("symbol") and not row.get("error"):
                                real_rows = True
                                break
                except (OSError, csv.Error):
                    real_rows = False
                if real_rows:
                    downloaded_symbols.extend(phase_symbols)
                    continue
                logger.warning("Phase %s has no valid rows; retrying", phase_path)

            records = load_phase_checkpoint(checkpoint_path)
            for idx, symbol in enumerate(phase_symbols):
                if is_stop_requested():
                    break
                saved = records.get(symbol)
                if saved and "data" in saved:
                    downloaded_symbols.append(symbol)
                    continue
                if saved and "error" in saved:
                    # Previous attempt failed; retry instead of reusing the error.
                    records.pop(symbol, None)

                update_heartbeat(symbol)
                try:
                    entry = {"symbol": symbol, "data": fetch_symbol(symbol)}
                except Exception as e:
                    logger.warning("Failed to download %s for %s: %s", kind, symbol, e)
                    entry = {"symbol": symbol, "error": str(e)}

                records[symbol] = entry
                append_phase_checkpoint(checkpoint_path, entry)
                if "data" in entry:
                    downloaded_symbols.append(symbol)
                self._update_download_state(
                    phase_index, len(downloaded_symbols), total_symbols,
                    running=True, current_kind=kind, current_symbol=symbol,
                    current_symbol_index=offset + idx + 1,
                )
                if progress_callback:
                    progress_callback(phase_index, offset + idx + 1, total_symbols, symbol)

            if is_stop_requested():
                break

            phase_data = [records[symbol] for symbol in phase_symbols if symbol in records]
            write_phase_csv(phase_data, phase_path)
            try:
                os.remove(checkpoint_path)
            except FileNotFoundError:
                pass
            update_heartbeat()
            phase_complete = all(
                symbol in records and "data" in records[symbol]
                for symbol in phase_symbols
            )
            self._update_download_state(
                phase_index, len(downloaded_symbols), total_symbols,
                running=True, current_kind=kind, current_symbol=None,
                current_symbol_index=min(offset + len(phase_symbols), total_symbols),
                completed_phase=phase_key if phase_complete else None,
            )
            if phase_complete:
                completed_phases.add(phase_key)
                self._update_download_state(
                    phase_index, len(downloaded_symbols), total_symbols,
                    running=True, current_kind=kind, current_symbol=None,
                    completed_phase=phase_key,
                    **{f"{kind}_phase_{phase_index}_finished": True},
                )
            if progress_callback:
                progress_callback(
                    phase_index, len(downloaded_symbols), total_symbols,
                    None, completed=True,
                )

        return len(downloaded_symbols)

    def download_5year_equity_daily(self, symbols=None, progress_callback=None):
        """Download five-year daily equity candles in resumable phases."""
        symbols = self._symbols_or_default(symbols)
        logger.info("Starting daily equity download for %s symbols (%s to %s)",
                    len(symbols), config.START_DATE, config.END_DATE)
        return self._download_phased(
            "equity_daily", symbols, EQUITY_PHASE_SIZE,
            lambda symbol: self.download_historical_data(
                symbol, config.START_DATE, config.END_DATE, "daily"
            ),
            progress_callback,
        )

    def download_recent_equity_1min(self, symbols=None, progress_callback=None):
        """Download the intraday window as 90-day Dhan-approved chunks."""
        symbols = self._symbols_or_default(symbols)
        end_date = date.today()
        start_date = date.today() - timedelta(days=5 * 365)
        windows = []
        while start_date < end_date:
            window_end = min(start_date + timedelta(days=89), end_date)
            windows.append((start_date, window_end))
            start_date = window_end + timedelta(days=1)
        logger.info("Starting 1-minute equity download across %s 90-day windows", len(windows))
        total = 0
        for idx, (window_start, window_end) in enumerate(windows, 1):
            if is_stop_requested():
                break
            logger.info("1-minute window %s/%s: %s to %s", idx, len(windows), window_start, window_end)
            total += self._download_phased(
                f"equity_1m_w{idx}", symbols, EQUITY_PHASE_SIZE,
                lambda symbol, ws=window_start, we=window_end: self.download_intraday_data(
                    symbol, ws.isoformat(), we.isoformat(), 1, oi=True
                ),
                progress_callback,
            )
        return total

    def download_5year_equity_1min(self, symbols=None, progress_callback=None):
        """Backward-compatible alias; the 5-year equity endpoint is daily."""
        return self.download_5year_equity_daily(symbols, progress_callback)

    def download_5year_rolling_expiry(self, symbols=None, progress_callback=None):
        """Download five years of rolling-options OI day-by-day for F&O underlyings."""
        try:
            import instruments
            fo_ids = instruments.security_ids()
        except Exception:
            fo_ids = {}
        if symbols is None and fo_ids:
            targets = sorted(fo_ids.items())
        else:
            targets = [(symbol, self._security_id(symbol))
                       for symbol in (symbols or self._symbols_or_default(None))]
        total = len(targets)
        written = 0
        for idx, (symbol, security_id) in enumerate(targets, 1):
            if is_stop_requested():
                break
            update_heartbeat(f"rolling:{symbol}")
            rows = self.download_rolling_options_range(
                security_id, config.START_DATE, config.END_DATE,
                progress_callback=progress_callback,
            )
            if not rows:
                logger.warning("No rolling-options rows for %s", symbol)
                continue
            required = {"oi", "iv", "strike", "spot", "open", "high", "low",
                        "close", "volume", "timestamp"}
            if not all(required.issubset(row) for row in rows):
                logger.warning("Rolling-options rows for %s failed field validation", symbol)
                continue
            path = os.path.join(config.INTERNAL_DIR, f"rolling_{symbol}.csv")
            os.makedirs(config.INTERNAL_DIR, exist_ok=True)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fields = ["symbol", "date"] + self.ROLLING_FIELDS + ["timestamp", "option_side"]
            with open(path, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(rows)
            written += len(rows)
            self._update_download_state(
                idx, written, total, running=True, current_kind="rolling_options_1m_oi",
                current_symbol=symbol,
            )
        return written

    def _update_download_state(self, phase_number, downloaded_count, total_count,
                               running=False, completed_phase=None, **details):
        """Persist progress and completed-phase metadata atomically under lock."""
        state_path = os.path.join(config.PHASES_DIR, "download_state.json")
        with _state_lock:
            try:
                current = self.get_download_state()
            except Exception:
                current = {}
            state = dict(current)
            state.update({
                "current_phase": phase_number if isinstance(phase_number, int)
                else int(phase_number.split("_")[-1]) if "_" in str(phase_number) else 0,
                "downloaded_count": downloaded_count,
                "total_count": total_count,
                "timestamp": datetime.now().isoformat(),
                "running": running,
            })
            state.update(details)
            state.setdefault("confirmed", [])
            completed = state.setdefault("completed_phases", [])
            if completed_phase and completed_phase not in completed:
                completed.append(completed_phase)
            os.makedirs(config.PHASES_DIR, exist_ok=True)
            tmp_path = state_path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(state, f, default=str)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, state_path)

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
                "confirmed": [], "completed_phases": [], "running": False}
