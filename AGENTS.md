# AGENTS.md

Project: Dhan Historical Data Downloader (Python/Flask)

## Overview
A Flask application that downloads 5 years of 1-minute equity data and rolling expiry data from the Dhan API in phases, exposing per-phase download links with **user confirmation required before proceeding to the next phase**.

## Repository layout
- `app/` — Python application
  - `app.py` — Flask routes: `/`, `/api/status`, `/api/start-download`, `/api/stop-download`, `/api/confirm-phase/<kind>/<n>`, `/download/equity/phase/<n>`, `/download/expiry/phase/<n>`
  - `config.py` — env loading, date range (START_DATE..END_DATE = last 5 years), directories
  - `dhan_client.py` — Dhan API client, phase-based download loops, global stop flag (`set_stop_requested`/`is_stop_requested`), **phase-confirmation registry** (`request_phase_confirm`/`confirm_phase_download`/`wait_for_phase_confirmation`)
  - `templates/index.html` — front page: running status badge, Start/Stop buttons, 5-year date progress (downloaded vs remaining days based on **confirmed** phases), phase download links with Confirm buttons
  - `gunicorn.conf.py`, `requirements.txt`
- `deploy.sh` — Ubuntu VPS deployment (systemd + gunicorn)
- `Dockerfile` — containerized deployment
- `README.md` — setup and usage

## Key behavior
- Downloads equity data in phases (~50 symbols/phase) and rolling expiry (~30 symbols/phase).
- After each phase file is saved, the download **waits** for user to download the file and click "Confirm" on the UI.
- Confirmation sets a threading.Event in `dhan_client._phase_confirm_events`, unblocking the download thread.
- Stop is supported via POST `/api/stop-download` (sets global stop flag; loops check it between symbols and while waiting for confirmation).
- Status includes `date_progress`: total_days (5 years), downloaded_days, remaining_days based on **confirmed** phase ratio.

## Environment
- Fill `app/.env` (gitignored) with DHAN_CLIENT_ID, DHAN_CLIENT_SECRET, DHAN_ACCESS_TOKEN. Optional: EQUITY_SYMBOLS (comma-separated).
- Endpoints that call Dhan (`get_equity_symbols`, `download_historical_data`, `download_rolling_expiry_data`) are placeholders — implement per official Dhan API docs.

## Commands
- Run locally: `cd app && python app.py` or gunicorn with `gunicorn --config gunicorn.conf.py app:app`
- Tests: manual via Flask test client (`python -c "from app import app; ..."`)

## Phase-confirmation workflow
1. User clicks **Start Download** → POST `/api/start-download`.
2. Background thread downloads phase N symbols, saves `phase_N.json` (or `expiry_phase_N.json`).
3. UI shows new phase with **Download** link and **Confirm** button.
4. User clicks **Download** to save the JSON file locally.
5. User clicks **Confirm** → POST `/api/confirm-phase/equity/N` (or `/expiry/N`).
6. Backend sets event → download thread proceeds to phase N+1.
7. Repeat until all equity + expiry phases complete.
