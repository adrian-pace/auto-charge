# ⚡ Auto Charge

A lightweight, programmatic FastAPI interface to control your Easee EV charger. Built for automation, this service acts as a bridge to the official Easee Developer API, allowing you to easily trigger charging sessions via simple internal HTTP requests.

---

## 🚀 Quickstart

### Option A: Run with Docker (Production Ready)
1. **Configure Secrets**: Ensure your server's secret directory is set up with your Easee credentials at `../secrets/auto-charge.env`:
   ```env
   EASEE_EMAIL=your_email@example.com
   EASEE_PASSWORD=your_secure_password
   EASEE_CHARGER_ID=your_charger_id
   NTFY_TOPIC=your_ntfy_topic
   ```
   See [Configuration](#️-configuration) for the optional settings.
2. **Start the Service**:
   ```bash
   docker compose up -d
   ```
   *Note: The container runs securely behind the `caddy_net` internal network without exposing ports to the host.*

### Option B: Local Development
1. **Clone & Configure**:
   ```bash
   git clone <your-repository-url>
   cd auto-charge
   echo -e "EASEE_EMAIL=your_email\nEASEE_PASSWORD=your_pass\nEASEE_CHARGER_ID=your_charger_id" > .env
   ```
2. **Run the Server**:
   Using `uv` (a fast Python package manager):
   ```bash
   uv run fastapi dev
   ```
3. **Verify the API login script**:
   ```bash
   uv run test_login.py
   ```
4. **Run the tests** (against a fake Easee, never the real charger):
   ```bash
   uv run python -m unittest test_charge_retry
   ```

---

## 📡 API Endpoints

Once running locally (`http://localhost:8000`), the following simple endpoints are exposed:

- **Start Charging**: `GET /start-charge/`
- **Stop Charging**: `GET /stop-charge/`

Each endpoint automatically handles authentication, fetches a fresh token, and sends the corresponding command to your specific Easee charger ID.

### How a charge is started

Easee acknowledges a start command even when the charger is offline, so `/start-charge/` keeps trying in the background until the charger confirms it:

1. If the charger is online and reports that no car is connected, the call returns `409` with `The car is not plugged in`, and nothing is retried.
2. Otherwise the call returns straight away. The service sends the start command, waits a minute, and checks the charger's status.
3. If the car is not charging, or the charger is unreachable, it tries again every 5 minutes for up to 6 hours.
4. The result is sent through [ntfy](https://ntfy.sh): charging, already full, not plugged in, or given up.

Calling `/start-charge/` again while it is retrying only extends the time limit. `/stop-charge/` cancels the retries. The pending charge is saved to a file, so it continues after a restart.

An offline charger's last known status stays visible in Easee, so "charging" only counts if the charger has been heard from since the start command, and "not plugged in" only if it has been heard from in the last 20 minutes.

*Interactive Documentation (Swagger): [http://localhost:8000/docs](http://localhost:8000/docs)*

---

## ⚙️ Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `NTFY_TOPIC` | none | ntfy topic for the results. Without it, results are only logged. |
| `NTFY_SERVER` | `https://ntfy.sh` | Your own ntfy server, if you have one. |
| `NTFY_TOKEN` | none | Access token, if the topic needs one. |
| `RETRY_INTERVAL_SECONDS` | `300` | Time between start attempts. |
| `RETRY_TIMEOUT_SECONDS` | `21600` | When to give up. |
| `CHECK_DELAY_SECONDS` | `60` | Wait between a start command and the status check. |
| `STATE_FILE` | `charge_state.json` (`/data/charge_state.json` in Docker) | Where the pending charge is saved. |

Anyone who knows the name of a topic on the public ntfy.sh server can read it, so pick a long random one.

In Docker, mount a volume at `/data` (as `docker-compose.yml` does). Without it, a pending charge is lost when the container is recreated.

---

## 🏗️ Architecture

- **`main.py`**: FastAPI routing and web server configuration.
- **`easee_api.py`**: Core asynchronous SDK to communicate with the Easee Developer API.
- **`charge_retry.py`**: The retry loop and its saved state.
- **`notify.py`**: Notifications through ntfy.
- **`config.py`**: Strongly typed environment variable validation using `pydantic-settings`.
- **`Dockerfile`**: A highly-optimized, multi-arch compatible container using the official Astral `uv` slim image, configured to run as a secure non-root `appuser`.

## 📦 Building the Docker Image

To build the image manually for both AMD64 and ARM64 architectures (including SLSA provenance and SBOMs):

```bash
# 1. Create a buildx builder instance (one-time setup)
docker buildx create --use --name production-builder

# 2. Build and push to Docker Hub
docker buildx build \
  --platform linux/amd64,linux/arm64 \
  --provenance=true \
  --sbom=true \
  --push \
  -t adrianpace/auto-charge:latest \
  .
```
