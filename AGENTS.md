# AGENTS.md

Project: Dhan Historical Data Downloader (Python/Flask)

## Overview
A Flask application that downloads Dhan market data continuously in phases and exposes each completed phase as a downloadable CSV link (labelled by the covered date range, not by phase number). It automatically advances between phases, checkpoints each completed symbol, and resumes from that checkpoint after Stop/Start. A background scheduler generates and verifies a fresh Dhan token daily at 11:00 PM Asia/Kolkata. The app runs on an Ubuntu VPS behind nginx with HTTPS and HTTP Basic Auth.

### Target vs. API reality (fit assessment)
The original target was "5 years of 1-minute data for all equity stocks + 5 years of rolling expiry data". Dhan's public API does not serve 5 years of 1-minute equity candles:
- `/v2/charts/historical` — daily candles, up to 5 years (used for the equity phases).
- `/v2/charts/intraday` — 1-minute candles, **last 5 trading days only**.
- `/v2/charts/rollingoption` — rolling expired-options candles (used for expiry phases, 1-minute interval over the configured 5-year window; Dhan may cap the range per symbol).

The implementation uses automatic phase progression and resumable symbol checkpoints, but uses daily candles for the 5-year equity leg. It cannot literally deliver 5-year 1-minute equity history from this API.

## Repository layout
- `app/`
  - `app.py` — Flask routes: `/`, `/api/status`, `/api/start-download`, `/api/stop-download`, `/api/confirm-phase/<kind>/<n>`, `/api/generate-token`, `/api/token-automation`, `/api/token-status`, `/download/equity/phase/<n>`, `/download/expiry/phase/<n>`
  - `config.py` — env loading, 5-year date range, directories, `REQUEST_DELAY`
  - `dhan_client.py` — `DhanClient` class, Dhan API calls, scrip-master symbol map, resumable phase loops, stop flag, and persisted state
  - `templates/index.html` — UI: status, daily token automation setup/status, manual token fallback, Start/Stop/Resume, date progress, and phase CSV links
  - `gunicorn.conf.py`, `requirements.txt`
- `deploy.sh` — Ubuntu VPS deployment (venv, systemd, ufw)
- `Dockerfile` — containerized deployment
- `README.md`, `AGENTS.md` — documentation

## Class design
- **`DhanClient`** (`dhan_client.py`) — single class. Owns a `requests.Session` with Dhan headers (`access-token`, `client-id`), client credentials, base URL, and methods:
  - Token: `generate_access_token(pin, totp)`, `verify_access_token()`
  - Symbols: `_security_map()`, `_security_id(symbol)`, `get_equity_symbols()`, `_symbols_or_default()`
  - Data: `download_historical_data()`, `download_rolling_expiry_data()`
  - Orchestration: `download_5year_equity_1min()`, `download_5year_rolling_expiry()`, `_download_phased()`
  - State: `_update_download_state()`, `get_download_state()`; per-symbol JSONL checkpoints are loaded/appended with `load_phase_checkpoint()` / `append_phase_checkpoint()`
  - Helper: `_check_api_result()`, `_request()`, static `_check_api_result()`

## Instance / process model
- `app.py` holds a **lazy module-level `client` instance** created by `init_client()`; all routes share it.
- Gunicorn runs **one worker with 8 gthread threads** (`gunicorn.conf.py`). This is required because the download thread, stop flag, scheduler guard, and shared client live in process memory; multiple workers could duplicate the scheduled token job and split download state.
- One background `threading.Thread` runs the download loop (`download_thread`); one background scheduler thread generates the daily token. `DOWNLOAD_RUNNING` mirrors download-thread liveness.
- Gunicorn `post_worker_init` and Flask `before_request` both call the idempotent `ensure_token_scheduler()`; only one scheduler thread starts per worker.
- `DhanClient.session` is a `requests.Session` reused for Dhan calls; `_auth_lock` serializes authenticated requests and header rotations. Token generation uses a one-off `requests.post` so the stale token is not sent to the auth endpoint.
- Deployment instances: `/opt/dhan-downloader` (app), `/etc/systemd/system/dhan-downloader.service`, nginx sites `dhan-downloader`, `dhan-subdomain`, `dhan-subdomain-ssl` on the VPS.

## Function / event reference
- `POST /api/generate-token` — manual body `{pin, totp}` → Dhan auth API → verifies profile before saving token to `.env` (chmod 600) and updating in-memory headers.
- `GET/POST /api/token-automation` — GET returns only configuration/schedule status; POST accepts `{client_id, pin, totp_secret}`, generates and verifies a token immediately, then saves credentials and schedule to `.env` with mode 0600. It never returns stored secrets.
- Daily token scheduler — generates a fresh TOTP from the stored Base32 seed and refreshes the Dhan token at 23:00 Asia/Kolkata, verifies it against `/v2/profile`, and updates `.env` plus live session headers.
- `GET /api/token-status` — calls `/v2/profile` → `{valid, message}`.
- `POST /api/start-download` — verifies token, resolves symbols, starts/resumes background thread; returns `400` for an invalid token.
- `POST /api/stop-download` — sets global stop flag; the in-flight API call is allowed to finish/checkpoint, then the thread exits.
- `POST /api/confirm-phase/<kind>/<n>` — optional bookkeeping only; no longer gates progression.
- `GET /api/status` — returns state + phase list + `date_progress` and heartbeat (`state`: idle/active/stalled; `last_activity`, `seconds_ago`, current symbol).
- `GET /download/<kind>/phase/<n>` — streams the phase CSV file (`text/csv`).
- Phase key format: `equity_<n>` / `expiry_<n>`.

## Event model
- **Confirm endpoint**: retained for compatibility/bookkeeping; confirmation no longer pauses the download loop.
- **Stop event**: module-global `_stop_requested` boolean with `set_stop_requested()` / `is_stop_requested()`; checked between symbol calls and before phase finalization.
- **HTTP events**: Flask request threads update state; the single-worker model makes those changes visible to the download and scheduler threads.
- **Token scheduler**: one daemon thread waits for 23:00 Asia/Kolkata, creates a current TOTP from the stored seed, verifies the issued token, then persists it and changes live session headers under `_auth_lock`.
- **Heartbeat event**: `update_heartbeat(symbol)` runs before each symbol API call and after each phase save; `get_heartbeat(running)` reports idle / active (≤60 s) / stalled. `reset_heartbeat()` runs at the start of each run.

## State management
- **Volatile (process memory)**: `client`, `download_thread`, `DOWNLOAD_RUNNING`, scheduler thread/guard/status in `app.py`; `_stop_requested`, `_security_map_cache`/`_security_map_ts`, and heartbeat (`_last_activity_ts`, `_last_symbol`, guarded by `_heartbeat_lock`) in `dhan_client.py`.
- **Persisted**:
  - `app/.env` — credentials and `DHAN_API_BASE_URL=https://api.dhan.co/v2`; token written atomically via `save_access_token()`.
  - `app/data/phases/download_state.json` — current category/phase/symbol, counts, timestamp, run status, `completed_phases[]`, and optional `confirmed[]` bookkeeping.
  - `app/data/phases/{equity_N,expiry_N}.checkpoint.jsonl` — append-only per-symbol results, flushed/fsynced after each API result; errors are retried on resume, successes are skipped.
  - `app/data/phases/phase_N.csv` / `expiry_phase_N.csv` — completed phase rows (`symbol`, readable `date`, `open`, `high`, `low`, `close`, `volume`, `timestamp`); serialized by `write_phase_csv()`.
  - `app/data/phases/token_scheduler_state.json` — last scheduled attempt date/result only; no secrets.
  - `app/data/security_master.csv` — cached Dhan scrip master (refreshed after 24 h).
- **Concurrency control**: `_state_lock` guards atomic `download_state.json` updates; the single download thread owns each JSONL checkpoint. `DhanClient._auth_lock` prevents requests from racing token header rotation.
- **Resume**: completed phases are skipped via `completed_phases[]`; within an interrupted phase, successful symbols are skipped from its JSONL checkpoint and failed symbols are retried. Stop waits for the current API request to return before saving its result.
- **Rate limiting**: `DHAN_REQUEST_DELAY` (default 0.25 s) is applied in a `finally` block after every API call, including failures.

## Environment
- `app/.env` (gitignored; chmod 0600 after UI updates): `DHAN_CLIENT_ID`, `DHAN_CLIENT_SECRET`, `DHAN_ACCESS_TOKEN`, `DHAN_AUTO_TOKEN_PIN`, `DHAN_TOTP_SECRET`, `DHAN_AUTO_TOKEN_ENABLED`, schedule settings, `DHAN_API_BASE_URL=https://api.dhan.co/v2`, `DOWNLOAD_DIR=./data`, `PHASE_SIZE_MB`, `MAX_CONCURRENT_DOWNLOADS`, `DHAN_REQUEST_DELAY`, optional `EQUITY_SYMBOLS` (empty = auto-detect all NSE_EQ 'EQ' series symbols from scrip master).
- The PIN and Base32 TOTP seed are stored in the restricted `.env` because unattended daily generation requires them. The UI only submits them over HTTPS, never echoes them back, and code avoids logging auth request exception URLs. They are plaintext at rest protected by filesystem permissions, not encrypted; never commit or share the `.env` file.
- The manual one-time token form accepts a current 6-digit TOTP code; that code is not persisted.

## Commands
- Local: `cd app && python app.py`, or `gunicorn --config gunicorn.conf.py app:app`
- VPS: `systemctl status|restart dhan-downloader`, `journalctl -u dhan-downloader -f`
- URLs: `https://dhan.optionscalperz.tech:8443/` and `http://live.optionscalperz.tech/dhan/`

## Continuous download and resume workflow
1. Configure automatic token generation in the UI with Dhan client ID, PIN, and the Base32 TOTP secret seed (not a current 6-digit code). The app verifies the generated token before storing credentials.
2. The scheduler generates a fresh token daily at 23:00 Asia/Kolkata, verifies it against `/v2/profile`, and updates the live API session and `.env`.
3. `POST /api/start-download` verifies the active token and starts the background download thread.
4. Equity phases of 50 symbols produce 5-year daily candles in `phase_N.csv`; expiry phases of 30 symbols produce rolling-option data in `expiry_phase_N.csv`.
5. The downloader automatically advances between completed CSV phases. Download links appear as files become available; marking a file downloaded is optional and does not pause progress.
6. Each symbol result is appended and fsynced to its phase JSONL checkpoint. A graceful Stop waits for the current API call, saves the result, and exits.
7. Start/Resume skips completed phases and successful symbols in an interrupted phase; failed symbols are retried. State survives application restarts.
8. The task ends when all symbols/phases are complete or the user requests Stop.

## Audit fixes applied
- Correct Dhan auth headers (`access-token` + `client-id`) instead of Bearer.
- Correct API endpoints (`/v2/charts/historical`, `/v2/charts/intraday`, `/v2/charts/rollingoption`, `/v2/profile`).
- Scrip master filtered to NSE / segment E / instrument EQUITY / series EQ; test scrips excluded.
- `completed_phases[]` is preserved on state updates; completed phases and per-symbol checkpoints resume without repeating successful work; legacy `confirmed[]` remains compatible.
- Invalid token preflight prevents thousands of failed API calls.
- Rate-limit delay applied on failures too.
- Single-worker gunicorn config documented and enforced.
