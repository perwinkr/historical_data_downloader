import os
from dotenv import load_dotenv
from datetime import datetime, timedelta

load_dotenv()

DHAN_CLIENT_ID = os.getenv("DHAN_CLIENT_ID", "")
DHAN_CLIENT_SECRET = os.getenv("DHAN_CLIENT_SECRET", "")
DHAN_ACCESS_TOKEN = os.getenv("DHAN_ACCESS_TOKEN", "")
DHAN_API_BASE_URL = os.getenv("DHAN_API_BASE_URL", "https://api.dhan.co")

DOWNLOAD_DIR = os.getenv("DOWNLOAD_DIR", "./data")
PHASE_SIZE_MB = int(os.getenv("PHASE_SIZE_MB", "100"))
MAX_CONCURRENT_DOWNLOADS = int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "2"))

# Small pause between Dhan API calls to stay within rate limits
REQUEST_DELAY = float(os.getenv("DHAN_REQUEST_DELAY", "0.25"))

EQUITY_DIR = os.path.join(DOWNLOAD_DIR, "equity")
EXPIRY_DIR = os.path.join(DOWNLOAD_DIR, "expiry")
PHASES_DIR = os.path.join(DOWNLOAD_DIR, "phases")
INTERNAL_DIR = os.path.join(DOWNLOAD_DIR, "internal")
EXPORTS_DIR = os.path.join(DOWNLOAD_DIR, "exports")
EXPORT_TARGET_MB = int(os.getenv("EXPORT_TARGET_MB", "300"))
EXPORT_MAX_MB = int(os.getenv("EXPORT_MAX_MB", "500"))

# Date range: last 5 years
END_DATE = datetime.now().strftime("%Y-%m-%d")
START_DATE = (datetime.now() - timedelta(days=5 * 365)).strftime("%Y-%m-%d")

TIMEFRAME = "1minute"

# List of equity stock symbols to download — configure with your Dhan watchlist
EQUITY_SYMBOLS = os.getenv("EQUITY_SYMBOLS", "").split(",") if os.getenv("EQUITY_SYMBOLS") else []
