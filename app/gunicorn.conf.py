# Gunicorn config for production on a small VPS.
# The app keeps download state, the stop flag and phase-confirmation events in
# process memory, so it must run as a SINGLE worker. Threads handle concurrent
# HTTP requests while sharing that state.
# Only nginx (on the same VPS) talks to the app; public access is via nginx
# with HTTP Basic Auth. Binding to localhost prevents bypassing that login.
bind = "127.0.0.1:5000"
workers = 1
worker_class = "gthread"
threads = 8
worker_connections = 1000
timeout = 300
keepalive = 5
max_requests = 1000
max_requests_jitter = 50
preload_app = True


def post_worker_init(worker):
    """Start daily token scheduling in the single application worker."""
    from app import ensure_token_scheduler
    ensure_token_scheduler()

# Logging
accesslog = "-"
errorlog = "-"
loglevel = "info"

# Security
limit_request_fields = 100
limit_request_field_size = 8190
limit_request_line = 4094

# Graceful shutdown
graceful_timeout = 30
