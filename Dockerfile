# RentSearch Autonomous 24/7 Production Dockerfile
FROM python:3.11-slim

# Prevent Python from writing .pyc files and enable unbuffered stdout/stderr
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080 \
    RENTSEARCH_DATA_DIR=/app/data \
    RENTSEARCH_DB_PATH=/app/data/rentsearch.db

# Install essential system dependencies (curl for healthchecks, sqlite3 for DB operations)
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    sqlite3 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies first for optimal Docker caching
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

# Copy project source code into container
COPY . /app

# Ensure persistent data directory exists
RUN mkdir -p /app/data

# Expose default HTTP port for container runners
EXPOSE 8080

# Autonomous container healthcheck querying the /health endpoint
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:${PORT:-8080}/health || exit 1

# Launch Telegram bot daemon with integrated MiniApp HTTP server
CMD ["python", "main.py", "--bot"]
