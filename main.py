import asyncio
import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException

from charge_retry import ChargeRetry
from config import settings
from easee_api import get_charger_status, get_easee_token_api, stop_charging

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

charge_retry = ChargeRetry()
# Keeps a start and a stop that arrive together from interleaving
lock = asyncio.Lock()


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not settings.ntfy_topic:
        logger.warning("NTFY_TOPIC is not set, so results will only be logged")
    charge_retry.resume()
    yield
    await charge_retry.shutdown()


app = FastAPI(lifespan=lifespan)


def _login_rejected(error: Exception) -> bool:
    return (
        isinstance(error, httpx.HTTPStatusError)
        and error.request.url.path.endswith("/accounts/login")
        and error.response.status_code in (400, 401, 403)
    )


@app.get("/start-charge/")
async def start_charge_endpoint():
    async with lock:
        try:
            tokens = await get_easee_token_api(settings.easee_email, settings.easee_password)
            status = await get_charger_status(tokens["accessToken"], settings.easee_charger_id)
        except Exception as e:
            if _login_rejected(e):
                raise HTTPException(status_code=400, detail=f"Easee login failed: {e}")
            # Easee being unreachable or the status being unknown is no reason not to try
            logger.warning("Could not read the charger status: %r", e)
            status = None

        if status and status.unplugged:
            await charge_retry.cancel()
            raise HTTPException(status_code=409, detail="The car is not plugged in")

        started = charge_retry.start()
        if not started:
            return {"message": "Already trying to start the charge"}
        if status and status.online:
            return {"message": "Starting the charge, a notification will confirm it"}
        return {"message": "The charger is unreachable, retrying until the car charges"}


@app.get("/stop-charge/")
async def stop_charge_endpoint():
    async with lock:
        # First, so that nothing restarts the charge even if the stop command fails
        was_pending = await charge_retry.cancel()
        try:
            tokens = await get_easee_token_api(settings.easee_email, settings.easee_password)
            await stop_charging(tokens["accessToken"], settings.easee_charger_id)
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e))
        if was_pending:
            return {"message": "Stop command sent, pending retries cancelled"}
        return {"message": "Charging stopped successfully"}
