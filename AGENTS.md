# AGENTS.md

Project: Dhan Historical Data Downloader (Python/Flask)

## Overview
A Flask application that downloads 5 years of 1-minute equity data and rolling expiry data from the Dhan API in phases, exposing per-phase download links.

## Repository layout
- `app/` — Python application
  - `app.py` — Flask routes: `/`, `/api/status`, `/api/start-download`, `/api/stop-download`, `/download/equity/phase/<n>`, `/download/expiry/phase/<n>`
  - `config.py` — env loading, date range (START_DATE..END_DATE = last 5 years), directories
  - `dhan_client.py` — Dhan API client, phase-based download loops, global stop flag (`set_stop_requested` / `is_stop_requested`)
  - `templates/index.html` — front page: running status badge, Start/Stop buttons, 5-year date progress (downloaded vs remaining days), phase download links
  - `gunicorn.conf.py`, `requirements.txt`
- `deploy.sh` — Ubuntu VPS deployment (systemd + gunicorn)
- `Dockerfile` — containerized deployment
- `README.md` — setup and usage

## Key behavior
- Downloads equity data in phases (~50 symbols/phase) and rolling expiry (~30 symbols/phase).
- Each phase is saved as JSON; a download link is exposed for each completed phase.
- Stop is supported via POST /api/stop-download (sets global stop flag; loops check it between symbols).
- Status includes `date_progress`: total_days (5 years), downloaded_days, remaining_days based on downloaded/total symbol ratio.

## Environment
- Fill `app/.env` (gitignored) with DHAN_CLIENT_ID, DHAN_CLIENT_SECRET, DHAN_ACCESS_TOKEN. Optional: EQUITY_SYMBOLS (comma-separated).
- Endpoints that call Dhan (`get_equity_symbols`, `download_historical_data`, `download_rolling_expiry_data`) are placeholders — implement per official Dhan API docs.

## Commands
- Run locally: `cd app && python app.py` or gunicorn with `gunicorn --config gunicorn.conf.py app:app`
- Tests: manual via Flask test client (`python -c "from app import app; ..."`)
