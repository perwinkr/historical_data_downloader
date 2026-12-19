# AGENTS.md

Project: Dhan Historical Data Downloader (Python/Flask)

## Overview
A Flask application that downloads Dhan market data in phases and exposes each completed phase as a downloadable CSV link (labelled by the covered date range, not by phase number). The download **waits for the user to download a phase and click Confirm** before starting the next phase. It runs on an Ubuntu VPS behind nginx with HTTPS and HTTP Basic Auth.

### Target vs. API reality (fit assessment)
The original target was "5 years of 1-minute data for all equity stocks + 5 years of rolling expiry data". Dhan's public API does not serve 5 years of 1-minute equity candles:
- `/v2/charts/historical` — daily candles, up to 5 years (used for the equity phases).
- `/v2/charts/intraday` — 1-minute candles, **last 5 trading days only**.
- `/v2/charts/rollingoption` — rolling expired-options candles (used for expiry phases, 1-minute interval over the configured 5-year window; Dhan may cap the range per symbol).

The implementation therefore keeps the requested **phase + confirmation workflow** and the requested **data windows**, but uses daily candles for the 5-year equity leg. It fits the workflow/activity target; it cannot literally deliver 5-year 1-minute equity history from this API.

## Repository layout
- `app/`
  - `app.py` — Flask routes: `/`, `/api/status`, `/api/start-download`, `/api/stop-download`, `/api/confirm-phase/<kind>/<n>`, `/api/generate-token`, `/api/token-status`, `/download/equity/phase/<n>`, `/download/expiry/phase/<n>`
  - `config.py` — env loading, 5-year date range, directories, `REQUEST_DELAY`
  - `dhan_client.py` — `DhanClient` class, Dhan API calls, scrip-master symbol map, phase loops, stop flag, confirmation registry, persisted state
  - `templates/index.html` — UI: status, token form, Start/Stop, date progress, phase links with Confirm buttons
  - `gunicorn.conf.py`, `requirements.txt`
- `deploy.sh` — Ubuntu VPS deployment (venv, systemd, ufw)
- `Dockerfile` — containerized deployment
- `README.md`, `AGENTS.md` — documentation

## Class design
- **`DhanClient`** (`dhan_client.py`) — single class. Owns a `requests.Session` with Dhan headers (`access-token`, `client-id`), client credentials, base URL, and methods:
  - Token: `generate_access_token(pin, totp)`, `verify_access_token()`
  - Symbols: `_security_map()`, `_security_id(symbol)`, `get_equity_symbols()`, `_symbols_or_default()`
  - Data: `download_historical_data()`, `download_rolling_expiry_data()`
  - Orchestration: `download_5year_equity_1min()`, `download_5year_rolling_expiry()`
  - State: `_update_download_state()`, `get_download_state()`
  - Helper: `_check_api_result()`, `_request()`, static `_check_api_result()`

## Instance / process model
- `app.py` holds a **lazy module-level `client` instance** created by `init_client()`; all routes share it.
- Gunicorn runs **one worker with 8 gthread threads** (`gunicorn.conf.py`). This is required because download state, the stop flag, and confirmation events live in process memory. Multiple workers would break confirmation.
- One background `threading.Thread` runs the download loop (`download_thread`); `DOWNLOAD_RUNNING` mirrors its liveness.
- `DhanClient.session` is a `requests.Session` reused for all Dhan calls; token generation uses a one-off `requests.post` so the stale token is not sent to the auth endpoint.
- Deployment instances: `/opt/dhan-downloader` (app), `/etc/systemd/system/dhan-downloader.service`, nginx sites `dhan-downloader`, `dhan-subdomain`, `dhan-subdomain-ssl` on the VPS.

## Function / event reference
- `POST /api/generate-token` — body `{pin, totp}` → Dhan auth API → saves token to `.env` (chmod 600) → updates in-memory session headers.
- `GET /api/token-status` — calls `/v2/profile` → `{valid, message}`.
- `POST /api/start-download` — verifies token, resolves symbols, starts background thread; returns `400` for invalid token (avoids a browser Basic-Auth re-prompt).
- `POST /api/stop-download` — sets global stop flag; loops check it between symbols and while waiting.
- `POST /api/confirm-phase/<kind>/<n>` — sets the phase `threading.Event` and appends the phase key to persisted `confirmed`.
- `GET /api/status` — returns state + phase list + `date_progress` derived from confirmed phase count, plus `heartbeat` (`state`: idle/active/waiting/stalled, `last_activity` ISO timestamp, `seconds_ago`, current symbol, waiting phase).
- `GET /download/<kind>/phase/<n>` — streams the phase CSV file (`text/csv`).
- Phase key format: `equity_<n>` / `expiry_<n>`.

## Event model
- **Confirm event**: `threading.Event` per phase key in `_phase_confirm_events`; created by `request_phase_confirm()`, set by `confirm_phase_download()`, awaited by `wait_for_phase_confirmation()` (0.5 s polling loop).
- **Stop event**: module-global `_stop_requested` boolean with `set_stop_requested()` / `is_stop_requested()`; checked by loops and the confirmation wait.
- **HTTP events**: Flask request threads mutate events/state; the single-process model makes those mutations visible to the download thread.
- **Token event**: successful generation mutates `client.session.headers` immediately (no restart needed) and persists the token for restarts.
- **Heartbeat event**: `update_heartbeat(symbol)` runs before every symbol API call and after each phase save; `set_waiting_phase(key)` marks the pause for user confirmation; `get_heartbeat(running)` reports idle / active (≤60 s) / waiting / stalled. `reset_heartbeat()` runs at the start of each run.

## State management
- **Volatile (process memory)**: `client`, `download_thread`, `DOWNLOAD_RUNNING` in `app.py`; `_stop_requested`, `_phase_confirm_events`, `_security_map_cache`/`_security_map_ts`, and the heartbeat (`_last_activity_ts`, `_last_symbol`, `_waiting_phase`, guarded by `_heartbeat_lock`) in `dhan_client.py`.
- **Persisted**:
  - `app/.env` — credentials and `DHAN_API_BASE_URL=https://api.dhan.co/v2`; token written atomically via `save_access_token()`.
  - `app/data/phases/download_state.json` — `current_phase`, `downloaded_count`, `total_count`, `timestamp`, `running`, `confirmed[]`.
  - `app/data/phases/phase_N.csv` / `expiry_phase_N.csv` — per-phase rows (`symbol`, `date`, `open`, `high`, `low`, `close`, `volume`, `timestamp`); serialized by `write_phase_csv()` which flattens Dhan's columnar response.
  - `app/data/security_master.csv` — cached Dhan scrip master (refreshed after 24 h).
- **Concurrency control**: `_state_lock` (RLock) guards all read/modify/write of `download_state.json`; `get_download_state()` also uses it. `_update_download_state()` copies existing state so `confirmed[]` survives each phase.
- **Resume**: loops skip phases whose key is already in `confirmed[]` (phase file must still exist).
- **Rate limiting**: `DHAN_REQUEST_DELAY` (default 0.25 s) is applied in a `finally` block after every API call, including failures.

## Environment
- `app/.env` (gitignored): `DHAN_CLIENT_ID`, `DHAN_CLIENT_SECRET`, `DHAN_ACCESS_TOKEN`, `DHAN_API_BASE_URL=https://api.dhan.co/v2`, `DOWNLOAD_DIR=./data`, `PHASE_SIZE_MB`, `MAX_CONCURRENT_DOWNLOADS`, `DHAN_REQUEST_DELAY`, optional `EQUITY_SYMBOLS` (empty = auto-detect all NSE_EQ 'EQ' series symbols from scrip master).
- PIN/TOTP are entered in the UI only; they are never stored.

## Commands
- Local: `cd app && python app.py`, or `gunicorn --config gunicorn.conf.py app:app`
- VPS: `systemctl status|restart dhan-downloader`, `journalctl -u dhan-downloader -f`
- URLs: `https://dhan.optionscalperz.tech:8443/` and `http://live.optionscalperz.tech/dhan/`

## Phase-confirmation workflow
1. Generate/verify token in the UI.
2. `POST /api/start-download` → background thread.
3. Equity phases of 50 symbols: 5-year daily candles → `phase_N.csv` (CSV rows with readable dates).
4. Expiry phases of 30 symbols: 1-minute rolling expired-options data → `expiry_phase_N.csv`.
5. UI shows Download + Confirm for the new phase.
6. User downloads the file, clicks Confirm → event set, `confirmed[]` persisted.
7. Thread continues to the next phase; already-confirmed phases are skipped after restart.
8. Process repeats until all phases complete.

## Audit fixes applied
- Correct Dhan auth headers (`access-token` + `client-id`) instead of Bearer.
- Correct API endpoints (`/v2/charts/historical`, `/v2/charts/intraday`, `/v2/charts/rollingoption`, `/v2/profile`).
- Scrip master filtered to NSE / segment E / instrument EQUITY / series EQ; test scrips excluded.
- `confirmed[]` no longer lost on state update; state writes locked; confirmed phases resumed.
- Invalid token preflight prevents thousands of failed API calls.
- Rate-limit delay applied on failures too.
- Single-worker gunicorn config documented and enforced.
