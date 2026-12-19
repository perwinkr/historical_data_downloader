import os
import json
import logging
import threading
from datetime import datetime
from flask import Flask, send_file, jsonify, request, render_template, abort
from config import (DHAN_CLIENT_ID, DHAN_CLIENT_SECRET, DHAN_ACCESS_TOKEN,
                    DHAN_API_BASE_URL, DOWNLOAD_DIR, PHASES_DIR, EQUITY_DIR,
                    EXPIRY_DIR, START_DATE, END_DATE)
from dhan_client import DhanClient, set_stop_requested, is_stop_requested

app = Flask(__name__)
client = None
download_thread = None
DOWNLOAD_RUNNING = False

logger = logging.getLogger(__name__)


def init_client():
    """Initialize Dhan client from environment variables."""
    global client
    if client is None:
        client = DhanClient(
            client_id=DHAN_CLIENT_ID,
            client_secret=DHAN_CLIENT_SECRET,
            access_token=DHAN_ACCESS_TOKEN,
            base_url=DHAN_API_BASE_URL,
        )


def list_phase_files():
    """Return sorted list of phase files (equity then expiry)."""
    phases = []
    if os.path.exists(PHASES_DIR):
        for f in os.listdir(PHASES_DIR):
            if f.startswith("phase_") and f.endswith(".json"):
                phases.append(("equity", f))
            elif f.startswith("expiry_phase_") and f.endswith(".json"):
                phases.append(("expiry", f))
    phases.sort(key=lambda x: (x[0], _phase_sort_key(x[1])))
    return phases


def _phase_sort_key(name):
    """Extract phase number from a phase filename for sorting."""
    stem = name.rsplit(".", 1)[0]
    digits = "".join(ch for ch in stem.split("_")[-1] if ch.isdigit())
    return int(digits) if digits else 0


def get_date_progress(state):
    """Compute 5-year date-range progress from downloaded symbol count."""
    try:
        start = datetime.strptime(START_DATE, "%Y-%m-%d")
        end = datetime.strptime(END_DATE, "%Y-%m-%d")
    except Exception:
        return None
    total_days = (end - start).days + 1
    downloaded = int(state.get("downloaded_count", 0) or 0)
    total = int(state.get("total_count", 0) or 0)
    if total > 0:
        fraction = min(1.0, downloaded / total)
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
    phases = list_phase_files()
    return render_template("index.html", phases=phases, state=state,
                           date_progress=get_date_progress(state))


@app.route("/download/equity/phase/<int:phase_num>")
def download_equity_phase(phase_num):
    """Download a specific phase of equity data as a JSON file."""
    phase_file = os.path.join(PHASES_DIR, f"phase_{phase_num}.json")
    if not os.path.exists(phase_file):
        abort(404, description="Phase not found")
    return send_file(
        phase_file,
        as_attachment=True,
        mimetype="application/json",
        download_name=f"equity_phase_{phase_num}.json",
    )


@app.route("/download/expiry/phase/<int:phase_num>")
def download_expiry_phase(phase_num):
    """Download a specific phase of rolling expiry data."""
    phase_file = os.path.join(PHASES_DIR, f"expiry_phase_{phase_num}.json")
    if not os.path.exists(phase_file):
        abort(404, description="Expiry phase not found")
    return send_file(
        phase_file,
        as_attachment=True,
        mimetype="application/json",
        download_name=f"expiry_phase_{phase_num}.json",
    )


def _download_loop(progress_callback):
    """Run full download in a background thread."""
    global DOWNLOAD_RUNNING
    try:
        symbols_downloaded = client.download_5year_equity_1min(
            progress_callback=progress_callback
        )
        symbols_downloaded += client.download_5year_rolling_expiry(
            progress_callback=progress_callback
        )
        client._update_download_state(
            "complete", symbols_downloaded,
            symbols_downloaded, running=False
        )
    except Exception as e:
        logger.error(f"Download failed: {e}")
    finally:
        DOWNLOAD_RUNNING = False


@app.route("/api/start-download", methods=["POST"])
def start_download_route():
    """Start the phased download process in the background."""
    global download_thread, DOWNLOAD_RUNNING
    if DOWNLOAD_RUNNING and download_thread is not None and download_thread.is_alive():
        return jsonify({"status": "already_running"})

    init_client()
    set_stop_requested(False)

    progress_results = []

    def progress_callback(phase, current, total, symbol, completed=False):
        progress_results.append({
            "phase": phase,
            "current": current,
            "total": total,
            "symbol": symbol,
            "completed": completed,
        })

    DOWNLOAD_RUNNING = True
    download_thread = threading.Thread(
        target=_download_loop, args=(progress_callback,), daemon=True
    )
    download_thread.start()

    return jsonify({"status": "started"})


@app.route("/api/stop-download", methods=["POST"])
def stop_download_route():
    """Stop the running download."""
    set_stop_requested(True)
    global DOWNLOAD_RUNNING
    if download_thread is not None and download_thread.is_alive():
        DOWNLOAD_RUNNING = False
    return jsonify({"status": "stop_requested"})


@app.route("/api/status")
def status():
    """Get current download status."""
    init_client()
    state = client.get_download_state()
    running = DOWNLOAD_RUNNING and download_thread is not None and download_thread.is_alive()
    state["running"] = running
    state["date_progress"] = get_date_progress(state)
    phases = list_phase_files()
    phase_names = [p[1] for p in phases]
    return jsonify({"state": state, "phases": phase_names})


if __name__ == "__main__":
    # Ensure directories exist
    os.makedirs(EQUITY_DIR, exist_ok=True)
    os.makedirs(EXPIRY_DIR, exist_ok=True)
    os.makedirs(PHASES_DIR, exist_ok=True)

    init_client()
    app.run(host="0.0.0.0", port=5000, debug=False)