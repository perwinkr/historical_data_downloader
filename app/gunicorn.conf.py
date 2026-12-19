import multiprocessing

# Gunicorn config for production on 4GB RAM VPS
bind = "0.0.0.0:5000"
workers = multiprocessing.cpu_count() * 2 + 1
worker_class = "sync"
worker_connections = 1000
timeout = 300
keepalive = 5
max_requests = 1000
max_requests_jitter = 50

# Memory management for 4GB RAM
worker_memory_limit_mb = 500
preload_app = True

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
