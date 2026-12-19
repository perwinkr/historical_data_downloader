# Dhan Historical Data Downloader

A Flask application that downloads 5 years of 1-minute equity data and rolling expiry data from the Dhan API, providing phased download links for incremental access.

## Architecture

The application works in phases to manage memory and bandwidth constraints:

1. **Phase-based downloading**: Data is downloaded in chunks (phases) of configurable symbol counts
2. **After each phase**: The downloaded data is saved and a downloadable link is generated
3. **User confirmation**: User downloads the phase and confirms completion
4. **Continues**: Application proceeds to the next phase until all data is downloaded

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

1. **Access the UI**: Open `http://localhost:5000` in your browser
2. **Start download**: Click "Start Download" to begin the phased download process
3. **Monitor progress**: The UI shows:
   - Current phase number
   - Progress bar (downloaded/total symbols)
   - List of completed phases with download links
4. **Download phases**: Each phase generates a downloadable JSON link
5. **Confirm completion**: After each phase, the user confirms the file is downloaded
6. **Continue**: Application automatically proceeds to the next phase

## Phase Structure

- **Equity phases**: Process ~50 symbols per phase (downloading 5 years of 1-min data)
- **Expiry phases**: Process ~30 symbols per phase (downloading rolling expiry data)
- **Download links**: `/download/equity/phase/{num}` and `/download/expiry/phase/{num}`
- **State persistence**: Download state is saved to `phases/download_state.json`

## Configuration

Edit `.env` to configure:

| Variable | Default | Description |
|---|---|---|
| `DHAN_CLIENT_ID` | — | Dhan API client ID |
| `DHAN_CLIENT_SECRET` | — | Dhan API client secret |
| `DHAN_ACCESS_TOKEN` | — | Dhan API access token |
| `PHASE_SIZE_MB` | `100` | Target size per phase in MB |
| `MAX_CONCURRENT_DOWNLOADS` | `2` | Max parallel API requests |
| `EQUITY_SYMBOLS` | — | Comma-separated list of symbols (optional; auto-detected if empty) |

## API Endpoints

| Endpoint | Method | Description |
|---|---|---|
| `/` | GET | Main UI |
| `/api/status` | GET | Current download status and phase links |
| `/api/start-download` | POST | Start the full 5-year data download |
| `/download/equity/phase/{num}` | GET | Download equity phase data |
| `/download/expiry/phase/{num}` | GET | Download expiry phase data |

## Data Format

Downloaded data is saved as JSON files with the following structure per symbol:

```json
[
  {
    "symbol": "RELIANCE",
    "data": { ... historical OHLCV data ... }
  }
]
```

## VPS Resource Notes

- **Memory**: Each phase processes ~50 equity symbols; memory usage stays within 4GB limit
- **Disk**: 50GB sufficient for 5 years of equity + expiry data across all phases
- **Bandwidth**: 4TB allows continuous API polling; user downloads phases incrementally
- **Timeout**: `gunicorn.conf.py` sets `timeout=300` (5 min) per worker; adjust if phases take longer

## Important Notes

1. **Dhan API endpoints** are placeholders — implement based on official Dhan API documentation
2. **Symbol list**: If `EQUITY_SYMBOLS` is empty, the app attempts `get_equity_symbols()` (which raises `NotImplementedError`). Configure your symbols in `.env` for immediate use.
3. **Rate limiting**: Be mindful of Dhan API rate limits. The app handles errors gracefully and continues on failures.
4. **Network**: Ensure VPS has outbound internet access to api.dhan.co
5. **Resume**: The phased approach allows resuming from any phase if the process is interrupted