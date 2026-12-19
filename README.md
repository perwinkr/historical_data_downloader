# Dhan Historical Data Downloader

A Flask application that downloads Dhan equity and rolling-expiry data into phased CSV files, automatically advances between phases, and resumes symbol-by-symbol after Stop/Start. A daily token scheduler refreshes the Dhan access token at 11:00 PM Asia/Kolkata.

## Architecture

The application works in phases to manage memory and bandwidth constraints:

1. **Phase-based downloading**: Data is downloaded in chunks (phases) of configurable symbol counts
2. **After each phase**: The downloaded data is saved and a downloadable link is generated
3. **Automatic progression**: The application proceeds to the next phase without waiting for confirmation
4. **Resumable checkpoints**: Each symbol result is saved so Stop/Start resumes at the first unfinished symbol

This approach is optimized for:
- **4GB RAM**: Each phase loads a manageable subset of symbols
- **50GB disk**: All phases persist to disk; only current phase is in memory
- **4TB bandwidth**: Download proceeds continuously; user can download phases incrementally

## Setup

### Prerequisites

- Dhan API credentials (client_id, client_secret, access_token)
- Ubuntu VPS with 4GB RAM, 50GB disk, 4TB bandwidth

### Quick Start (Ubuntu)

```bash
# 1. Clone repository
git clone <your-repo-url>
cd dhan-downloader

# 2. Make deploy script executable
chmod +x deploy.sh

# 3. Run deployment
./deploy.sh

# 4. Access the application
# Open http://your-vps-ip:5000 in a browser
```

### Manual Setup (without deploy script)

```bash
# 1. Create virtual environment
python3 -m venv venv
source venv/bin/activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Configure .env file
cat > .env << 'EOF'
DHAN_CLIENT_ID=your_client_id_here
DHAN_CLIENT_SECRET=your_client_secret_here
DHAN_ACCESS_TOKEN=your_access_token_here
DOWNLOAD_DIR=./data
PHASE_SIZE_MB=100
MAX_CONCURRENT_DOWNLOADS=2
EQUITY_SYMBOLS=RELIANCE,TCS,INFY  # Optional: comma-separated symbols
EOF

# 4. Create data directories
mkdir -p data/equity data/expiry phases

# 5. Run the application
gunicorn --config gunicorn.conf.py app:app
```

### Docker Deployment

```bash
# Build image
docker build -t dhan-downloader .

# Run container (pass credentials via environment)
docker run -d \
  -p 5000:5000 \
  -v $(pwd)/data:/app/data \
  -e DHAN_CLIENT_ID=your_id \
  -e DHAN_CLIENT_SECRET=your_secret \
  -e DHAN_ACCESS_TOKEN=your_token \
  dhan-downloader
```

## Usage

1. **Access the UI**: Open the application in a browser over HTTPS.
2. **Configure daily token generation**: Enter the Dhan client ID, PIN, and TOTP secret seed (Base32 setup key, not the current 6-digit code). The app verifies the setup immediately and stores the credentials in the VPS `.env` file with mode 0600. These secrets are plaintext at rest with filesystem access restricted; never commit or share the `.env` file.
3. **Start download**: Click "Start / Resume Download". The downloader proceeds automatically through phases.
4. **Monitor progress**: The UI displays token schedule status, heartbeat, current symbol, progress, and CSV links.
5. **Stop/resume**: Stop is graceful. Start resumes from saved symbol checkpoints; successful symbols and completed phases are not downloaded again.
6. **Daily token refresh**: Once configured, a fresh TOTP-based access token is generated and verified daily at 11:00 PM Asia/Kolkata, whether or not a download is active.

## Phase Structure

- **Equity phases**: Process ~50 symbols per phase (5-year daily candles; Dhan does not provide 5-year 1-minute equity history)
- **Expiry phases**: Process ~30 symbols per phase (rolling expired-options data, subject to Dhan API availability)
- **Download links**: `/download/equity/phase/{num}` and `/download/expiry/phase/{num}` serve CSV
- **State persistence**: Progress and completed phases are saved to `data/phases/download_state.json`; per-symbol JSONL checkpoints support resume

## Configuration

Edit `.env` to configure:

| Variable | Default | Description |
|---|---|---|
| `DHAN_CLIENT_ID` | — | Dhan API client ID |
| `DHAN_CLIENT_SECRET` | — | Dhan API client secret |
| `DHAN_ACCESS_TOKEN` | — | Dhan API access token, refreshed by scheduler |
| `DHAN_AUTO_TOKEN_PIN` | UI setup | PIN stored on VPS for daily token generation |
| `DHAN_TOTP_SECRET` | UI setup | Base32 authenticator seed stored on VPS |
| `DHAN_AUTO_TOKEN_ENABLED` | `false` | Enables 11:00 PM Asia/Kolkata token scheduler |
| `PHASE_SIZE_MB` | `100` | Target size per phase in MB |
| `MAX_CONCURRENT_DOWNLOADS` | `2` | Max parallel API requests |
| `EQUITY_SYMBOLS` | — | Comma-separated list of symbols (optional; auto-detected if empty) |

## API Endpoints

| Endpoint | Method | Description |
|---|---|---|
| `/` | GET | Main UI |
| `/api/status` | GET | Current download status and phase links |
| `/api/start-download` | POST | Start/resume the continuous data download |
| `/api/stop-download` | POST | Gracefully stop and checkpoint the download |
| `/api/token-automation` | GET/POST | Configure or inspect daily token generation (secrets never returned) |
| `/download/equity/phase/{num}` | GET | Download equity phase data |
| `/download/expiry/phase/{num}` | GET | Download expiry phase data |

## Data Format

Completed phase files are CSVs with one row per candle and columns such as `symbol`, `date`, `open`, `high`, `low`, `close`, `volume`, and `timestamp`. Interrupted-phase JSONL checkpoints are internal resume files, not user downloads.

## VPS Resource Notes

- **Memory**: Each phase processes ~50 equity symbols; memory usage stays within 4GB limit
- **Disk**: 50GB sufficient for 5 years of equity + expiry data across all phases
- **Bandwidth**: 4TB allows continuous API polling; user downloads phases incrementally
- **Timeout**: `gunicorn.conf.py` sets `timeout=300` (5 min) per worker; adjust if phases take longer

## Important Notes

1. **Dhan API limits**: Five-year equity history uses daily candles; Dhan's public API does not provide five years of 1-minute equity history.
2. **Symbol list**: If `EQUITY_SYMBOLS` is empty, the app dynamically loads and filters the Dhan scrip master for NSE EQ equities.
3. **Rate limiting**: Be mindful of Dhan API rate limits. The app handles errors gracefully and continues on failures.
4. **Network**: Ensure VPS has outbound internet access to api.dhan.co
5. **Resume**: The phased approach allows resuming from any phase if the process is interrupted