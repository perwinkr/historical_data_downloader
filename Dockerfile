FROM python:3.13-slim

# Set working directory
WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Create app user (non-root)
RUN useradd -m -u 1000 app

# Copy application files
COPY . /app/

# Set permissions
RUN chown -R app:app /app

# Switch to app user
USER app

# Create virtual environment
RUN python -m venv /app/venv

# Install Python dependencies
COPY requirements.txt /app/requirements.txt
RUN /app/venv/bin/pip install --no-cache-dir -r /app/requirements.txt

# Expose port
EXPOSE 5000

# Environment variables (set at runtime or via .env file)
ENV DHAN_CLIENT_ID=""
ENV DHAN_CLIENT_SECRET=""
ENV DHAN_ACCESS_TOKEN=""
ENV DOWNLOAD_DIR=/app/data

# Start the application
WORKDIR /app
CMD ["/app/venv/bin/gunicorn", "--config", "/app/gunicorn.conf.py", "app:app"]