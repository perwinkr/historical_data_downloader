# AGENTS.md

Project: Dhan Historical Data Downloader (Python/Flask)

## Overview
A Flask application that downloads Dhan market data continuously and exposes completed, size-bounded CSV exports. Export filenames state the data format and covered date range, not phase numbers. It automatically advances between phases, checkpoints each completed symbol, and resumes from that checkpoint after Stop/Start. A background scheduler generates and verifies a fresh Dhan token daily at 11:00 PM Asia/Kolkata. The app runs on an Ubuntu VPS behind nginx with HTTPS and HTTP Basic Auth.

### Target vs. API reality (fit assessment)
The original target was "5 years of 1-minute data for all equity stocks + 5 years of rolling expiry data". Dhan's documented five-year equity endpoint is daily; its 1-minute endpoint accepts up to 90 days per request:
- `/v2/charts/historical` — daily candles, up to 5 years (used for the equity phases).
- `/v2/charts/intraday` — ranged minute candles (1/5/15/25/60-minute intervals). A direct five-year request is rejected by Dhan with `Data for Intraday Charts can be fetched for 90 days at a time`; the downloader splits its five-year 1-minute request into consecutive 90-day windows. Dhan's v2 data reference exposes Open Interest on this endpoint via `oi=True`; the app requests it and includes `open_interest` in the export columns.
- `/v2/charts/rollingoption` — rolling expired-options candles with open interest over up to five years, **one day per API call** (a five-year range returns HTTP 400). Supported: `expiryFlag` `WEEK`/`MONTH`, `expiryCode` 1/2/3 (near/next/far), `strike` `ATM`/`ATM±N`, intervals 1/5/15/25/60, OPTIDX/OPTSTK on NSE_FNO/BSE_FNO. `requiredData` exposes `oi`, OHLC, `iv`, `volume`, `strike`, `spot`. The Dhan docs pages serve generic HTML, so rules were confirmed from Dhan's official SDK/skills and live API probes. Root cause of earlier HTTP 400: the app requested a multi-year range and sent an invalid extra `dhanClientId` field; with a one-day range and the exact payload, the API returns 200 with `data.ce` containing all requested arrays (390 rows/day). Rate limiting applies per user.

The implementation attempts five-year 1-minute equity coverage in 90-day windows and includes OI from the intraday endpoint. It also keeps the documented five-year daily endpoint as a separate dataset. The rolling-options leg now downloads real one-day-per-call expired-options data for all F&O-matched underlyings, validates that every requested field (`oi`, OHLC, `iv`, `strike`, `spot`, `volume`, `timestamp`) is present in `data.ce`/`data.pe`, and publishes `ROLLING_OPTIONS_1MIN_OI_...` CSVs. Only descriptive, completed CSV exports are published to users; internal phase/checkpoint files are hidden.

## Instrument universe (F&O-matched)
- `app/instruments.py` downloads and caches Dhan's **detailed** security master (`https://images.dhan.co/api-data/api-scrip-master-detailed.csv`, refreshed daily) and derives the current NSE tradable universe from it.
- `build_fo_universe()` builds: all NSE/EQ equities (`SECURITY_ID` → `UNDERLYING_SYMBOL`, the real trading ticker), underlying IDs with FUTSTK futures, underlying IDs with OPTSTK options, and the **matched** set that has both futures and options. `TEST` scrips are excluded.
- The downloader's `get_equity_symbols()` uses these matched symbols by default (`FO_UNIVERSE_ONLY=true`); the compact scrip master remains the fallback if the detailed master is unavailable. `_security_id()` resolves IDs from the matched universe as well as the compact map.
- `/api/universe` exposes counts and matched symbols; `?refresh=true` forces a fresh master download, and a snapshot is written to `data/phases/fo_universe.json`. The UI shows the matched count.
- The NSE pre-open page (user-supplied URL) is client-rendered and its data API is not reachable from the VPS, so it cannot be scraped reliably. Per user decision, the authoritative Dhan detailed master is used as the current-universe source; no NSE scraping is attempted.

## Repository layout
- `app/`
  - `app.py` — Flask routes: `/`, `/api/status`, `/api/universe`, `/api/start-download`, `/api/stop-download`, `/api/generate-token`, `/api/token-automation`, `/api/token-status`, `/download/files/<filename>`
  - `config.py` — env loading, 5-year date range, directories, `REQUEST_DELAY`, export size settings
  - `instruments.py` — Dhan detailed-master download/cache and F&O-matched universe builder
  - `dhan_client.py` — `DhanClient` class, Dhan API calls, scrip-master symbol map, resumable phase loops, stop flag, and persisted state
  - `templates/index.html` — UI: status, daily token automation setup/status, manual token fallback, Start/Stop/Resume, date progress, and descriptive export links
  - `gunicorn.conf.py`, `requirements.txt`
- `deploy.sh` — Ubuntu VPS deployment (venv, systemd, ufw)
- `Dockerfile` — containerized deployment
- `README.md`, `AGENTS.md` — documentation

## Class design
- **`DhanClient`** (`dhan_client.py`) — single class. Owns a `requests.Session` with Dhan headers (`access-token`, `client-id`), client credentials, base URL, and methods:
  - Token: `generate_access_token(pin, totp)`, `verify_access_token()`
  - Symbols: `_security_map()`, `_security_id(symbol)` (detailed-master IDs first), `get_equity_symbols()` (F&O-matched by default), `_symbols_or_default()`
  - Data: `download_historical_data()`, `download_intraday_data()`, `download_rolling_expiry_data()`
  - Orchestration: `download_5year_equity_daily()`, `download_recent_equity_1min()` (21 90-day windows), `download_5year_rolling_expiry()`, `_download_phased()`
  - Exports: `build_download_exports()` merges completed phases into 200–500 MB descriptive CSVs and writes a manifest.
  - State: `_update_download_state()`, `get_download_state()`; per-symbol JSONL checkpoints use `load_phase_checkpoint()` / `append_phase_checkpoint()`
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
- `GET /api/status` — returns state + published download metadata + `date_progress`, heartbeat, and `current_download` (a human-readable label such as "5-year equity 1-minute historical data (OHLCV + OI) — window 3") so the UI states exactly what is downloading.
- `GET /download/files/<filename>` — serves only manifest-listed export CSVs (`text/csv`).
- `POST /api/delete-download` — body `{filename}`; after the user confirms download in the UI, deletes the published CSV, removes it from the manifest, and records it in `deleted_exports.json` so it is not regenerated on later runs.

## Event model
- **Confirm endpoint**: removed; phase confirmation no longer gates progression.
- **Stop event**: module-global `_stop_requested` boolean with `set_stop_requested()` / `is_stop_requested()`; checked between symbol calls and before phase finalization.
- **HTTP events**: Flask request threads update state; the single-worker model makes those changes visible to the download and scheduler threads.
- **Token scheduler**: one daemon thread waits for 23:00 Asia/Kolkata, creates a current TOTP from the stored seed, verifies the issued token, then persists it and changes live session headers under `_auth_lock`.
- **Heartbeat event**: `update_heartbeat(symbol)` runs before each symbol API call and after each phase save; `get_heartbeat(running)` reports idle / active (≤60 s) / stalled. `reset_heartbeat()` runs at the start of each run.

## State management
- **Volatile (process memory)**: `client`, `download_thread`, `DOWNLOAD_RUNNING`, scheduler thread/guard/status in `app.py`; `_stop_requested`, `_security_map_cache`/`_security_map_ts`, and heartbeat (`_last_activity_ts`, `_last_symbol`, guarded by `_heartbeat_lock`) in `dhan_client.py`.
- **Persisted**:
  - `app/.env` — credentials and `DHAN_API_BASE_URL=https://api.dhan.co/v2`; token written atomically via `save_access_token()`.
  - `app/data/phases/download_state.json` — current category/phase/symbol, counts, timestamp, run status, `completed_phases[]`, and optional `confirmed[]` bookkeeping.
  - `app/data/internal/*.checkpoint.jsonl` — append-only per-symbol results, flushed/fsynced after each API result; errors are retried on resume, successes are skipped.
  - `app/data/internal/phase_N.csv`, `intraday_wN_phase_N.csv`, `expiry_phase_N.csv` — internal per-phase rows; not exposed for download.
  - `app/data/exports/<DATASET>_<START>_<END>_partNNN.csv` — user-facing CSVs with readable `date` and OHLCV/OI columns. `download_manifest.json` records format, timeframe, coverage, rows, and file sizes. `deleted_exports.json` records filenames confirming user download/deletion so they are not regenerated from internal phases.
  - `app/data/phases/token_scheduler_state.json` — last scheduled attempt date/result only; no secrets.
  - `app/data/security_master.csv` — cached Dhan scrip master (refreshed after 24 h).
- **Concurrency control**: `_state_lock` guards atomic `download_state.json` updates; the single download thread owns each JSONL checkpoint. `DhanClient._auth_lock` prevents requests from racing token header rotation.
- **Resume**: completed phases are skipped via `completed_phases[]`; within an interrupted phase, successful symbols are skipped from its JSONL checkpoint and failed symbols are retried. Stop waits for the current API request to return before saving its result.
- **Rate limiting**: `DHAN_REQUEST_DELAY` (default 0.25 s) is applied in a `finally` block after every API call, including failures.

## Environment
- `app/.env` (gitignored; chmod 0600 after UI updates): `DHAN_CLIENT_ID`, `DHAN_CLIENT_SECRET`, `DHAN_ACCESS_TOKEN`, `DHAN_AUTO_TOKEN_PIN`, `DHAN_TOTP_SECRET`, `DHAN_AUTO_TOKEN_ENABLED`, schedule settings, `DHAN_API_BASE_URL=https://api.dhan.co/v2`, `DOWNLOAD_DIR=./data`, `PHASE_SIZE_MB`, `MAX_CONCURRENT_DOWNLOADS`, `DHAN_REQUEST_DELAY`, `EXPORT_TARGET_MB` (default 300), `EXPORT_MAX_MB` (default 500), optional `EQUITY_SYMBOLS` (empty = auto-detect all NSE_EQ 'EQ' series symbols from scrip master). `MAX_CONCURRENT_DOWNLOADS` must be an integer; a malformed value can break config loading and expose secret text in diagnostics—fix the line and rotate affected credentials if that occurs.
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
4. The 5-year daily equity dataset and the 5-year 1-minute equity dataset (21 consecutive 90-day windows, `oi=True`) each process 50 symbols per internal phase. The 1-minute export filename is `NSE_EQ_1MIN_OHLCV_OI_...` and includes `open_interest`. The rolling-options leg downloads one calendar day per request for each F&O-matched underlying at ~1.5 s throttling, validates all `oi`/OHLC/`iv`/`strike`/`spot`/`volume` fields in `data.ce` and `data.pe`, and exports `ROLLING_OPTIONS_1MIN_OI_<start>_<end>_partNNN.csv`.
5. Completed internal phases are merged into user-facing CSV exports named `<DATASET>_<START_DATE>_<END_DATE>_partNNN.csv`, e.g. `NSE_EQ_1MIN_OHLCV_2021-12-20_2026-12-18_part001.csv`; the filename states format/coverage, not phase numbers. `build_download_exports()` targets 300 MB and caps parts at 500 MB, with smaller final parts when necessary.
6. Each symbol result is appended and fsynced to an internal JSONL checkpoint. A graceful Stop waits for the current API call, saves the result, and exits.
7. Start/Resume skips complete datasets/phases and successful symbols in an interrupted phase; failed symbols are retried. Internal phases and checkpoints live under `data/internal/`; published CSVs, `download_manifest.json`, and `deleted_exports.json` live under `data/exports/`. Each published CSV has a "Downloaded — Delete" button: after the user confirms they saved the file, the API deletes it and records the name so future export rebuilds skip it.
8. The task ends when all enabled datasets are complete or the user requests Stop.

## Resume verification and data validation
- `verify_resume_point()` runs on every `POST /api/start-download`: it checks persisted phase/completion flags and the expected next symbol, then records the result in `resume_check`. Fresh starts are allowed; a corrupted resume state is rejected with HTTP 409 instead of silently restarting. Only finish flags belonging to the current symbol list are counted, so stale flags from an older run cannot falsely prove resumption.
- `validate_export_file()` runs before each CSV part is published: required columns, non-empty rows, no error rows, finite numeric OHLCV/OI/timestamps, readable dates, and `high >= low` are checked. Failed files are recorded with `valid: false`, omitted from `/api/status` and `/`, and blocked at `/download/files/<filename>`; the UI shows "Data invalid — withheld".
- Data correctness on disk is re-confirmed while serving because status only exposes entries that passed validation at export time.

## Audit fixes applied
- Root cause of the run ending with `run_status: error` / `NameError`: the end-of-run rolling-option probe referenced `config.START_DATE` without importing `config` in `app.py`. The import was added; the probe can no longer abort a completed download.
- Root cause of stale/resumed progress being wrong: error-only phase files were marked finished, `downloaded_count` was shared across all 1-minute windows, and failed checkpoint entries were reused. `_dataset_finished()` now requires real rows on disk, completed phases with only errors are retried, and failed checkpoint entries are removed so the symbol is re-fetched. `resume_check` records the verifier result on each start.
- Correct Dhan auth headers (`access-token` + `client-id`) instead of Bearer.
- Correct API endpoints (`/v2/charts/historical`, `/v2/charts/intraday`, `/v2/charts/rollingoption`, `/v2/profile`).
- Scrip master filtered to NSE / segment E / instrument EQUITY / series EQ; test scrips excluded.
- `completed_phases[]` is preserved on state updates; completed phases and per-symbol checkpoints resume without repeating successful work; legacy `confirmed[]` remains compatible.
- Invalid token preflight prevents thousands of failed API calls.
- Rate-limit delay applied on failures too.
- Single-worker gunicorn config documented and enforced.
