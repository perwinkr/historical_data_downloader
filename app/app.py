import os
import json
import logging
import threading
import math
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import pyotp
from flask import Flask, send_file, send_from_directory, jsonify, request, render_template, abort
import config
from config import (DHAN_CLIENT_ID, DHAN_CLIENT_SECRET, DHAN_ACCESS_TOKEN,
                    DHAN_API_BASE_URL, DOWNLOAD_DIR, PHASES_DIR, INTERNAL_DIR,
                    EXPORTS_DIR, EQUITY_DIR, EXPIRY_DIR, START_DATE, END_DATE)
import instruments
from dhan_client import (DhanClient, set_stop_requested, is_stop_requested,
                         confirm_phase_download, save_access_token, save_env_values,
                         reset_heartbeat, get_heartbeat, build_download_exports,
                         rolling_oi_probe, verify_resume_point,
                         EQUITY_PHASE_SIZE, EXPIRY_PHASE_SIZE)

app = Flask(__name__)
client = None
download_thread = None
DOWNLOAD_RUNNING = False

logger = logging.getLogger(__name__)


def init_client():
    """Initialize Dhan client from the current process configuration."""
    global client
    if client is None:
        client = DhanClient(
            client_id=os.getenv("DHAN_CLIENT_ID", DHAN_CLIENT_ID),
            client_secret=os.getenv("DHAN_CLIENT_SECRET", DHAN_CLIENT_SECRET),
            access_token=os.getenv("DHAN_ACCESS_TOKEN", DHAN_ACCESS_TOKEN),
            base_url=os.getenv("DHAN_API_BASE_URL", DHAN_API_BASE_URL),
        )


TOKEN_TIMEZONE = "Asia/Kolkata"
TOKEN_SCHEDULE_TIME = "23:00"
_token_scheduler_started = False
_token_scheduler_lock = threading.Lock()
_token_scheduler_wakeup = threading.Event()
_token_scheduler_status_lock = threading.Lock()
_token_scheduler_status = {"last_run_at": None, "last_result": "not_run", "last_error": None}


def _token_scheduler_state_path():
    return os.path.join(PHASES_DIR, "token_scheduler_state.json")


def _load_token_scheduler_status():
    global _token_scheduler_status
    try:
        with open(_token_scheduler_state_path(), "r", encoding="utf-8") as f:
            saved = json.load(f)
        with _token_scheduler_status_lock:
            _token_scheduler_status.update(saved)
    except (OSError, ValueError):
        pass


def _save_token_scheduler_status(status):
    with _token_scheduler_status_lock:
        _token_scheduler_status.update(status)
        current = dict(_token_scheduler_status)
    os.makedirs(PHASES_DIR, exist_ok=True)
    path = _token_scheduler_state_path()
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(current, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)


def _automatic_token_configured():
    return all(os.getenv(key, "").strip() for key in (
        "DHAN_CLIENT_ID", "DHAN_AUTO_TOKEN_PIN", "DHAN_TOTP_SECRET"
    )) and os.getenv("DHAN_AUTO_TOKEN_ENABLED", "false").lower() == "true"


def token_automation_status():
    with _token_scheduler_status_lock:
        last = dict(_token_scheduler_status)
    return {
        "enabled": _automatic_token_configured(),
        "configured": bool(os.getenv("DHAN_CLIENT_ID") and
                            os.getenv("DHAN_AUTO_TOKEN_PIN") and
                            os.getenv("DHAN_TOTP_SECRET")),
        "scheduled_time": TOKEN_SCHEDULE_TIME,
        "timezone": TOKEN_TIMEZONE,
        **last,
    }


def _generate_scheduled_token(credentials=None):
    """Generate and verify a token using saved or newly submitted credentials."""
    init_client()
    credentials = credentials or {}
    client_id = str(credentials.get("client_id", os.getenv("DHAN_CLIENT_ID", ""))).strip()
    pin = str(credentials.get("pin", os.getenv("DHAN_AUTO_TOKEN_PIN", ""))).strip()
    secret = str(credentials.get("totp_secret", os.getenv("DHAN_TOTP_SECRET", "")))
    secret = secret.strip().replace(" ", "").replace("-", "").upper()
    if not client_id or not pin or not secret:
        raise RuntimeError("Automatic token credentials are not configured")

    previous_id = client.client_id
    previous_token = client.access_token
    previous_header_id = client.session.headers.get("client-id")
    with client._auth_lock:
        client.client_id = client_id
        client.session.headers.update({"client-id": client_id})
    try:
        current_totp = pyotp.TOTP(secret).now()
        token = client.generate_access_token(pin, current_totp)
        valid, message = client.verify_access_token()
        if not valid:
            raise RuntimeError(f"Dhan token verification failed: {message}")
        save_env_values({
            "DHAN_CLIENT_ID": client_id,
            "DHAN_AUTO_TOKEN_PIN": pin,
            "DHAN_TOTP_SECRET": secret,
            "DHAN_AUTO_TOKEN_ENABLED": "true",
            "DHAN_TOKEN_TIMEZONE": TOKEN_TIMEZONE,
            "DHAN_TOKEN_SCHEDULE_TIME": TOKEN_SCHEDULE_TIME,
            "DHAN_ACCESS_TOKEN": token,
        })
        os.environ.update({
            "DHAN_CLIENT_ID": client_id,
            "DHAN_AUTO_TOKEN_PIN": pin,
            "DHAN_TOTP_SECRET": secret,
            "DHAN_AUTO_TOKEN_ENABLED": "true",
            "DHAN_ACCESS_TOKEN": token,
        })
        return message
    except Exception:
        with client._auth_lock:
            client.client_id = previous_id
            client.session.headers.update({"client-id": previous_header_id or previous_id})
            client.access_token = previous_token
            client.session.headers.update({"access-token": previous_token})
        raise


def _token_scheduler_loop():
    _load_token_scheduler_status()
    last_attempt_date = None
    with _token_scheduler_status_lock:
        prior_run = _token_scheduler_status.get("last_scheduled_date")
    if prior_run:
        try:
            last_attempt_date = datetime.strptime(prior_run, "%Y-%m-%d").date()
        except ValueError:
            pass

    last_result = None
    while True:
        with _token_scheduler_status_lock:
            prior_run = _token_scheduler_status.get("last_scheduled_date")
            last_result = _token_scheduler_status.get("last_result")
        if prior_run:
            try:
                saved_attempt_date = datetime.strptime(prior_run, "%Y-%m-%d").date()
                if last_attempt_date is None or saved_attempt_date > last_attempt_date:
                    last_attempt_date = saved_attempt_date
            except ValueError:
                pass
        if not _automatic_token_configured():
            _token_scheduler_wakeup.wait(60)
            _token_scheduler_wakeup.clear()
            continue
        now = datetime.now(ZoneInfo(TOKEN_TIMEZONE))
        scheduled = now.replace(hour=23, minute=0, second=0, microsecond=0)
        if now < scheduled:
            delay = max(1, (scheduled - now).total_seconds())
        elif last_attempt_date != now.date():
            delay = 0
        elif last_result == "failed":
            delay = 300
        else:
            delay = max(1, (scheduled + timedelta(days=1) - now).total_seconds())
        if _token_scheduler_wakeup.wait(delay):
            _token_scheduler_wakeup.clear()
            continue

        now = datetime.now(ZoneInfo(TOKEN_TIMEZONE))
        scheduled = now.replace(hour=23, minute=0, second=0, microsecond=0)
        if now < scheduled:
            continue
        if last_attempt_date == now.date() and last_result != "failed":
            continue
        last_attempt_date = now.date()
        last_result = "running"
        scheduled_date = now.date().isoformat()
        _save_token_scheduler_status({
            "last_scheduled_date": scheduled_date,
            "last_run_at": now.isoformat(),
            "last_result": "running",
            "last_error": None,
        })
        try:
            _generate_scheduled_token()
            _save_token_scheduler_status({"last_result": "success", "last_error": None})
            logger.info("Scheduled Dhan token generation succeeded")
        except Exception as exc:
            # Never log exception text: auth libraries may include request URLs.
            _save_token_scheduler_status({
                "last_result": "failed",
                "last_error": type(exc).__name__,
            })
            logger.error("Scheduled Dhan token generation failed (%s)", type(exc).__name__)


def ensure_token_scheduler():
    """Start at most one daily token scheduler thread in this worker process."""
    global _token_scheduler_started
    with _token_scheduler_lock:
        if _token_scheduler_started:
            return
        _token_scheduler_started = True
        threading.Thread(
            target=_token_scheduler_loop,
            name="dhan-token-scheduler",
            daemon=True,
        ).start()


@app.before_request
def _ensure_background_scheduler():
    ensure_token_scheduler()


def list_download_files():
    """Return only completed, descriptive export files (never internal phases)."""
    manifest_path = os.path.join(EXPORTS_DIR, "download_manifest.json")
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            entries = json.load(f)
    except (OSError, ValueError):
        return []
    available = []
    for item in entries:
        filename = item.get("filename", "")
        if not filename or os.path.basename(filename) != filename:
            continue
        path = os.path.join(EXPORTS_DIR, filename)
        if os.path.isfile(path) and item.get("valid") is not False:
            entry = dict(item)
            entry["size_bytes"] = os.path.getsize(path)
            entry["valid"] = True
            available.append(entry)
    return sorted(available, key=lambda item: item.get("filename", ""))


def _deleted_exports():
    path = os.path.join(EXPORTS_DIR, "deleted_exports.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return set(data) if isinstance(data, list) else set()
    except (OSError, ValueError):
        return set()


def _record_deleted_export(filename):
    path = os.path.join(EXPORTS_DIR, "deleted_exports.json")
    deleted = _deleted_exports()
    deleted.add(filename)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(sorted(deleted), f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)


def _export_internal_phases(kind, filename_prefix):
    paths = []
    if os.path.isdir(INTERNAL_DIR):
        paths = [
            os.path.join(INTERNAL_DIR, name)
            for name in os.listdir(INTERNAL_DIR)
            if name.startswith(filename_prefix) and name.endswith(".csv")
        ]
    exported = build_download_exports(kind, paths, EXPORTS_DIR)
    deleted = _deleted_exports()
    kept = []
    for item in exported:
        if item.get("filename") in deleted:
            try:
                os.remove(os.path.join(EXPORTS_DIR, item["filename"]))
            except FileNotFoundError:
                pass
        else:
            kept.append(item)
    if len(kept) != len(exported):
        manifest_path = os.path.join(EXPORTS_DIR, "download_manifest.json")
        try:
            with open(manifest_path, "r", encoding="utf-8") as f:
                manifest = json.load(f)
        except (OSError, ValueError):
            manifest = []
        removed_names = {i.get("filename") for i in exported if i not in kept}
        manifest = [i for i in manifest if i.get("filename") not in removed_names]
        with open(manifest_path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2)
        os.replace(manifest_path + ".tmp", manifest_path)
    return kept


def get_date_progress(state):
    """Estimate date-range progress from completed data phases."""
    try:
        start = datetime.strptime(START_DATE, "%Y-%m-%d")
        end = datetime.strptime(END_DATE, "%Y-%m-%d")
    except Exception:
        return None
    total_days = (end - start).days + 1
    total = int(state.get("total_count", 0) or 0)
    completed = set(state.get("completed_phases") or [])
    completed.update(state.get("confirmed") or [])
    completed_count = len(completed)
    # Current enabled datasets: 5-year daily equity + recent 1-minute equity.
    if total > 0:
        total_phases = 2 * math.ceil(total / EQUITY_PHASE_SIZE)
    else:
        total_phases = 0
    if total_phases > 0:
        fraction = min(1.0, completed_count / total_phases)
    else:
        fraction = 0.0
    downloaded_days = int(round(total_days * fraction))
    remaining_days = total_days - downloaded_days
    return {
        "start_date": START_DATE,
        "end_date": END_DATE,
        "total_days": total_days,
        "downloaded_days": max(0, downloaded_days),
        "remaining_days": max(0, remaining_days),
        "downloaded_percent": round(fraction * 100, 2),
        "remaining_percent": round((1 - fraction) * 100, 2),
    }


@app.route("/")
def index():
    """Main UI showing download status, controls, and phase download links."""
    init_client()
    state = client.get_download_state()
    downloads = list_download_files()
    return render_template("index.html", download_files=downloads, state=state,
                           date_progress=get_date_progress(state))


@app.route("/download/files/<path:filename>")
def download_data_file(filename):
    """Serve only manifest-listed, completed export CSVs."""
    if os.path.basename(filename) != filename or not filename.endswith(".csv"):
        abort(404)
    if filename not in {item.get("filename") for item in list_download_files()}:
        abort(404, description="Download file not found or withheld by validation")
    return send_from_directory(
        EXPORTS_DIR, filename, as_attachment=True, mimetype="text/csv"
    )


@app.route("/api/delete-download", methods=["POST"])
def delete_download_route():
    """Delete a published export after the user confirms they downloaded it."""
    data = request.get_json(silent=True) or {}
    filename = str(data.get("filename", "")).strip()
    if not filename or os.path.basename(filename) != filename or not filename.endswith(".csv"):
        return jsonify({"status": "error", "error": "Invalid filename"}), 400
    if filename not in {item.get("filename") for item in list_download_files()}:
        return jsonify({"status": "error", "error": "Download file not found"}), 404
    try:
        os.remove(os.path.join(EXPORTS_DIR, filename))
    except FileNotFoundError:
        pass
    _record_deleted_export(filename)
    manifest_path = os.path.join(EXPORTS_DIR, "download_manifest.json")
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        manifest = [item for item in manifest if item.get("filename") != filename]
        with open(manifest_path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(manifest_path + ".tmp", manifest_path)
    except (OSError, ValueError):
        pass
    return jsonify({"status": "deleted", "filename": filename})


@app.route("/api/confirm-phase/<kind>/<int:phase_num>", methods=["POST"])
def confirm_phase_route(kind, phase_num):
    """User confirms they downloaded a phase file; app proceeds to next phase."""
    if kind not in ("equity", "expiry"):
        abort(404)
    phase_key = f"{kind}_{phase_num}"
    confirm_phase_download(phase_key)
    return jsonify({"status": "confirmed", "phase": phase_key})


@app.route("/api/token-automation", methods=["GET", "POST"])
def token_automation_route():
    """Read schedule status or securely configure daily token generation."""
    if request.method == "GET":
        return jsonify(token_automation_status())

    data = request.get_json(silent=True) or {}
    credentials = {
        "client_id": str(data.get("client_id", "")).strip(),
        "pin": str(data.get("pin", "")).strip(),
        "totp_secret": str(data.get("totp_secret", "")).strip(),
    }
    if not all(credentials.values()):
        return jsonify({"status": "error", "error": "Client ID, PIN, and TOTP secret seed are required."}), 400
    credentials["totp_secret"] = credentials["totp_secret"].replace(" ", "").replace("-", "").upper()
    try:
        # Validate TOTP seed shape before making an auth request.
        pyotp.TOTP(credentials["totp_secret"]).now()
        message = _generate_scheduled_token(credentials)
    except Exception as exc:
        logger.error("Token automation setup failed (%s)", type(exc).__name__)
        return jsonify({
            "status": "error",
            "error": "Setup could not be verified with Dhan. Check the client ID, PIN, TOTP seed, and Dhan availability.",
        }), 400

    configured_at = datetime.now(ZoneInfo(TOKEN_TIMEZONE))
    setup_status = {
        "last_run_at": configured_at.isoformat(),
        "last_result": "success",
        "last_error": None,
    }
    if configured_at.hour >= 23:
        setup_status["last_scheduled_date"] = configured_at.date().isoformat()
    _save_token_scheduler_status(setup_status)
    ensure_token_scheduler()
    _token_scheduler_wakeup.set()
    return jsonify({
        "status": "configured",
        "message": message,
        "scheduled_time": TOKEN_SCHEDULE_TIME,
        "timezone": TOKEN_TIMEZONE,
    })


@app.route("/api/generate-token", methods=["POST"])
def generate_token_route():
    """Generate a fresh Dhan access token from PIN + TOTP and save it to .env."""
    data = request.get_json(silent=True) or {}
    pin = str(data.get("pin", "")).strip()
    totp = str(data.get("totp", "")).strip()
    if not pin or not totp:
        return jsonify({"status": "error", "error": "PIN and TOTP are required"}), 400

    init_client()
    previous_token = client.access_token
    try:
        token = client.generate_access_token(pin, totp)
        valid, message = client.verify_access_token()
        if not valid:
            with client._auth_lock:
                client.access_token = previous_token
                client.session.headers.update({"access-token": previous_token})
            return jsonify({"status": "error", "error": f"Token verification failed: {message}"}), 502
        save_access_token(token)
        os.environ["DHAN_ACCESS_TOKEN"] = token
        return jsonify({"status": "ok", "valid": True, "message": message})
    except Exception as e:
        with client._auth_lock:
            client.access_token = previous_token
            client.session.headers.update({"access-token": previous_token})
        # Exception messages may contain request details; never log auth request URLs.
        logger.error("Manual token generation failed (%s)", type(e).__name__)
        return jsonify({"status": "error", "error": "Token generation failed; check the credentials and Dhan service status."}), 400


@app.route("/api/universe")
def universe_route():
    """Show the F&O-matched universe derived from Dhan's detailed master."""
    refresh = request.args.get("refresh", "").lower() == "true"
    try:
        universe = instruments.build_fo_universe(force_refresh=refresh)
        instruments.save_universe_snapshot(universe)
        return jsonify({
            "equity_count": len(universe["equities"]),
            "futures_count": len(universe["futures"]),
            "options_count": len(universe["options"]),
            "matched_count": len(universe["matched"]),
            "symbols": [item["symbol"] for item in universe["matched"]],
            "source": universe["source"],
        })
    except Exception as exc:
        logger.error("Universe build failed (%s)", type(exc).__name__)
        return jsonify({"status": "error", "error": "Could not build the instrument universe."}), 502


@app.route("/api/token-status")
def token_status_route():
    """Check whether the currently stored Dhan token is still valid."""
    init_client()
    valid, message = client.verify_access_token()
    return jsonify({"valid": valid, "message": message})


def _download_loop(progress_callback, symbols):
    """Run the supported daily and recent-minute equity datasets continuously."""
    global DOWNLOAD_RUNNING
    daily_exports = []
    intraday_exports = []
    rolling_exports = []
    try:
        client.download_5year_equity_daily(symbols=symbols, progress_callback=progress_callback)
        if not is_stop_requested():
            daily_exports = _export_internal_phases("equity_daily", "phase_")
        if not is_stop_requested():
            client.download_recent_equity_1min(symbols=symbols, progress_callback=progress_callback)
        if not is_stop_requested():
            intraday_exports = _export_internal_phases("equity_1m", "intraday_w")
        oi_status = "not_attempted"
        if not is_stop_requested():
            ok, diagnostic = rolling_oi_probe(
                client, "13", config.END_DATE, config.END_DATE
            )
            oi_status = "available" if ok else f"unavailable_{diagnostic}"
            if ok:
                client.download_5year_rolling_expiry(progress_callback=progress_callback)
                rolling_exports = _export_internal_phases("rolling_options_1m_oi", "rolling_")
        stopped = is_stop_requested()
        current = client.get_download_state()
        exports_present = daily_exports + intraday_exports + rolling_exports or list_download_files()
        client._update_download_state(
            current.get("current_phase", 0),
            current.get("downloaded_count", 0),
            current.get("total_count", 0),
            running=False,
            run_status="stopped" if stopped else "complete",
            dataset_status={
                "equity_daily": "available" if any(x.get("kind") == "equity_daily" for x in exports_present) else "pending_resume" if stopped else "no_data",
                "equity_1m": "available" if any(x.get("kind") == "equity_1m" for x in exports_present) else "pending_resume" if stopped else "no_data",
                "rolling_options_1m_oi": "available" if rolling_exports else oi_status,
            },
            current_symbol=None,
            last_error=None,
        )
    except Exception as e:
        logger.error("Download failed (%s)", type(e).__name__)
        current = client.get_download_state()
        client._update_download_state(
            current.get("current_phase", 0),
            current.get("downloaded_count", 0),
            current.get("total_count", 0),
            running=False, run_status="error",
            last_error=type(e).__name__, current_symbol=None,
        )
    finally:
        DOWNLOAD_RUNNING = False


@app.route("/api/start-download", methods=["POST"])
def start_download_route():
    """Start the phased download process in the background."""
    global download_thread, DOWNLOAD_RUNNING
    if download_thread is not None and download_thread.is_alive():
        return jsonify({"status": "already_running"})

    init_client()
    set_stop_requested(False)
    reset_heartbeat()

    # Refuse to start with an invalid token: otherwise every symbol request
    # would fail and fill phase files with errors.
    token_valid, token_message = client.verify_access_token()
    if not token_valid:
        return jsonify({
            "status": "error",
            "error": f"Dhan access token is invalid ({token_message}). Generate a fresh token first.",
        }), 400

    # Validate that symbols are configured before starting the download
    try:
        symbols = client._symbols_or_default(None)
    except NotImplementedError:
        symbols = []
    if not symbols:
        return jsonify({
            "status": "error",
            "error": "No equity symbols configured. Set EQUITY_SYMBOLS in .env or implement get_equity_symbols per Dhan API docs."
        }), 400

    progress_results = []

    def progress_callback(phase, current, total, symbol, completed=False):
        progress_results.append({
            "phase": phase,
            "current": current,
            "total": total,
            "symbol": symbol,
            "completed": completed,
        })

    previous_state = client.get_download_state()
    resume_ok, resume_report = verify_resume_point(
        previous_state, symbols, EQUITY_PHASE_SIZE, "equity_daily"
    )
    logger.info("Resume check: %s", resume_report)
    fresh_start = not previous_state.get("completed_phases") and not previous_state.get("current_symbol")
    if not resume_ok and not fresh_start:
        return jsonify({
            "status": "error",
            "error": "Resume check failed: no valid checkpoint found. Start a fresh download.",
            "resume_check": resume_report,
        }), 409
    client._update_download_state(
        previous_state.get("current_phase", 0),
        previous_state.get("downloaded_count", 0),
        previous_state.get("total_count", len(symbols)),
        running=True, run_status="running", last_error=None,
        resume_check=resume_report,
    )
    DOWNLOAD_RUNNING = True
    download_thread = threading.Thread(
        target=_download_loop, args=(progress_callback, symbols), daemon=True
    )
    download_thread.start()

    return jsonify({"status": "started"})


@app.route("/api/stop-download", methods=["POST"])
def stop_download_route():
    """Stop the running download."""
    set_stop_requested(True)
    if download_thread is not None and download_thread.is_alive():
        return jsonify({"status": "stop_requested"})
    return jsonify({"status": "stopped"})


DATASET_LABELS = {
    "equity_daily": "5-year equity historical data (Daily OHLCV)",
    "equity_1m": "5-year equity 1-minute historical data (OHLCV + OI)",
    "rolling_options_1m_oi": "Rolling expired-options 1-minute data (OI)",
}


def describe_current_download(state, running):
    """Return a human-readable label for what the worker is downloading now."""
    if not running:
        return "Idle"
    kind = str(state.get("current_kind") or "")
    if kind in DATASET_LABELS:
        label = DATASET_LABELS[kind]
    elif kind.startswith("equity_1m_w"):
        label = DATASET_LABELS["equity_1m"]
        label += " — window " + kind.split("_w")[-1]
    else:
        label = "Starting / preparing download"
    return label


@app.route("/api/status")
def status():
    """Get current download status."""
    init_client()
    state = client.get_download_state()
    running = DOWNLOAD_RUNNING and download_thread is not None and download_thread.is_alive()
    state["running"] = running
    state["stop_requested"] = is_stop_requested() and running
    state["heartbeat"] = get_heartbeat(running)
    state["date_progress"] = get_date_progress(state)
    state["current_download"] = describe_current_download(state, running)
    downloads = list_download_files()
    return jsonify({"state": state, "downloads": downloads})


if __name__ == "__main__":
    # Ensure directories exist
    os.makedirs(EQUITY_DIR, exist_ok=True)
    os.makedirs(EXPIRY_DIR, exist_ok=True)
    os.makedirs(PHASES_DIR, exist_ok=True)
    os.makedirs(INTERNAL_DIR, exist_ok=True)
    os.makedirs(EXPORTS_DIR, exist_ok=True)

    init_client()
    app.run(host="0.0.0.0", port=5000, debug=False)