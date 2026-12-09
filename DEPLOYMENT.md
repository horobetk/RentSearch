# RentSearch Production Deployment Guide (24/7 Autonomous)

This guide provides complete instructions for deploying the **RentSearch** real estate aggregation and notification service to major cloud and container hosting platforms with 24/7 continuous uptime.

---

## Architecture Overview

RentSearch runs as a unified daemon combining:
1. **Telegram Bot Daemon & Scheduler**: Periodic automated search passes, user event handling, and notification dispatch.
2. **MiniApp Web Server**: Static asset hosting for Telegram Mini App (`settings.html`, `index.html`) and an autonomous HTTP health endpoint (`/health`).
3. **SQLite Persistent Database**: Local ACID storage for listings, user settings, access whitelist, price history, and distributed scheduler mutex locks (`rentsearch.db`).

---

## Required Environment Variables

Configure the following environment variables across all hosting platforms:

| Variable | Required | Default | Description |
|---|---|---|---|
| `PORT` | Yes (in Cloud) | `8080` | Port for the MiniApp web server and `/health` probe. Set automatically by Render/Railway/Fly.io. |
| `TELEGRAM_BOT_TOKEN` | Yes | — | Telegram Bot API token obtained from [@BotFather](https://t.me/BotFather). |
| `TELEGRAM_CHAT_ID` | Optional | — | Default admin Telegram Chat ID for alerts and monitoring. |
| `TELEGRAM_WEBAPP_URL` | Yes | — | Public URL where MiniApp assets are served (e.g., `https://your-app.onrender.com`). |
| `GEMINI_API_KEY` | Optional | — | Google Gemini API key for automated listing analysis and photo scoring. |
| `GOOGLE_SHEETS_WEBHOOK_URL` | Optional | — | Webhook URL for bi-directional sync of access whitelist ("Users & Access"). |
| `RENTSEARCH_DATA_DIR` | Yes | `/app/data` | Directory path for persistent SQLite database and user preferences. |
| `RENTSEARCH_DB_PATH` | Yes | `/app/data/rentsearch.db` | Absolute path to the SQLite database file on persistent volume. |
| `PYTHONUNBUFFERED` | Recommended | `1` | Ensures container stdout/stderr logs stream in real time. |

---

## Persistent Volume Requirement

> ⚠️ **CRITICAL: SQLite Persistence**
> Cloud containers run with ephemeral file systems. Without a persistent volume mounted at `/app/data`, all database records, user whitelists, and preferences will be wiped on container restart or redeploy. Always mount a persistent volume at `/app/data`.

---

## Platform Deployment Instructions

### 1. Render (render.com)

Render supports Docker web services with persistent disks.

1. **Create Web Service**:
   - Link your Git repository on Render Dashboard.
   - Choose **Environment**: `Docker`.
   - Set **Branch**: `main` (or active branch).
2. **Add Persistent Disk**:
   - Navigate to **Disks** in settings.
   - Click **Add Disk**:
     - Name: `rentsearch-data`
     - Mount Path: `/app/data`
     - Size: `1 GB` (or larger)
3. **Set Environment Variables**:
   - `PORT`: `8080` (or leave default Render mapping)
   - `TELEGRAM_BOT_TOKEN`: `<your_bot_token>`
   - `TELEGRAM_CHAT_ID`: `<your_chat_id>`
   - `TELEGRAM_WEBAPP_URL`: `https://<your-service-name>.onrender.com`
   - `RENTSEARCH_DATA_DIR`: `/app/data`
   - `RENTSEARCH_DB_PATH`: `/app/data/rentsearch.db`
   - `GEMINI_API_KEY`: `<your_gemini_key>` (if enabled)
   - `GOOGLE_SHEETS_WEBHOOK_URL`: `<your_sheets_url>` (if enabled)
4. **Health Check Path**:
   - Set **Health Check Path** to `/health`.
5. **Deploy**:
   - Click **Create Web Service**. Render builds the `Dockerfile`, mounts the persistent volume, and starts the bot daemon.

---

### 2. Railway (railway.app)

Railway provides native Docker container hosting with attached persistent volumes.

1. **Deploy from GitHub**:
   - In Railway dashboard, click **New Project** -> **Deploy from GitHub repo**.
2. **Add Volume**:
   - In service settings, select **Volumes** -> **Add Volume**.
   - Set **Mount Path**: `/app/data`.
3. **Configure Variables**:
   - Add all variables listed in the Environment Variables table (`TELEGRAM_BOT_TOKEN`, `RENTSEARCH_DB_PATH`, `PORT`, etc.).
   - Set `TELEGRAM_WEBAPP_URL` to `https://${{RAILWAY_PUBLIC_DOMAIN}}`.
4. **Healthcheck**:
   - Under **Deploy**, set **Healthcheck Path** to `/health`.
   - Set **Healthcheck Timeout** to `10` seconds.

---

### 3. Fly.io

Fly.io runs Docker apps close to users with persistent block storage (`flyctl`).

1. **Initialize Fly App**:
   ```bash
   fly launch --no-deploy
   ```
2. **Create Persistent Volume**:
   ```bash
   fly volumes create rentsearch_data --size 1 --region fra
   ```
3. **Configure `fly.toml`**:
   Ensure `fly.toml` includes volume mounting and health checks:
   ```toml
   app = "rentsearch"
   primary_region = "fra"

   [build]
     dockerfile = "Dockerfile"

   [env]
     PORT = "8080"
     RENTSEARCH_DATA_DIR = "/app/data"
     RENTSEARCH_DB_PATH = "/app/data/rentsearch.db"
     PYTHONUNBUFFERED = "1"

   [mounts]
     source = "rentsearch_data"
     destination = "/app/data"

   [http_service]
     internal_port = 8080
     force_https = true
     auto_stop_machines = false
     auto_start_machines = true
     min_machines_running = 1

     [[http_service.checks]]
       interval = "30s"
       timeout = "5s"
       grace_period = "10s"
       method = "GET"
       path = "/health"
   ```
4. **Set Secrets**:
   ```bash
   fly secrets set TELEGRAM_BOT_TOKEN="<token>" TELEGRAM_CHAT_ID="<id>" TELEGRAM_WEBAPP_URL="https://rentsearch.fly.dev"
   ```
5. **Deploy**:
   ```bash
   fly deploy
   ```

---

### 4. Hugging Face Spaces (Docker)

Hugging Face Spaces allows hosting Docker containers with persistent storage.

1. **Create Space**:
   - Select **Docker** SDK with Blank template.
2. **Enable Persistent Storage**:
   - Under Space Settings, enable **Persistent Storage** (mounts at `/data`).
   - Set `RENTSEARCH_DATA_DIR=/data` and `RENTSEARCH_DB_PATH=/data/rentsearch.db`.
3. **Set Secrets**:
   - Navigate to **Settings** -> **Variables and secrets**.
   - Add `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `TELEGRAM_WEBAPP_URL`, `GEMINI_API_KEY`.
4. **Push Repository**:
   - Connect Git remote and push repository. Hugging Face builds `Dockerfile` and opens port 7860 or mapped `PORT`.

---

## Health Check & Monitoring

The server exposes an HTTP `/health` probe:
- **Endpoint**: `GET /health`
- **Success Response (HTTP 200 OK)**:
  ```json
  {
    "status": "ok",
    "timestamp": "2026-11-18T23:00:00.000000+00:00",
    "service": "rentsearch",
    "version": "1.0.0"
  }
  ```
- **Headers Returned**:
  - `Content-Type: application/json`
  - `Access-Control-Allow-Origin: *`
  - `Cache-Control: no-cache, no-store, must-revalidate`

Configure uptime monitors (e.g., UptimeRobot, BetterStack) to poll `GET https://<your-domain>/health` every 1–5 minutes. This keeps free-tier instances awake and monitors daemon responsiveness.

---

## Mutex & Concurrency Protection

RentSearch includes multi-layer concurrency control:
1. **In-process Lock**: `BotDaemon._scan_lock` ensures simultaneous user `/check_now` commands or scheduler ticks never initiate overlapping scraping passes.
2. **Distributed Database Lease Lock**: `scheduler_locks` table in SQLite with TTL expiry protects multi-instance container deployments against split-brain scheduled passes.
