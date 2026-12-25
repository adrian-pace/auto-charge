import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import IntEnum
from typing import Dict

import httpx

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

HTTP_TIMEOUT = 15

# An idle charger reports a reading about every 15 minutes
READING_MAX_AGE = timedelta(minutes=20)

# https://developer.easee.com/docs/charger-observation-ids
OP_MODE = 109
CONNECTED_TO_CLOUD = 250
# Readings the charger sends itself. Their timestamps show when it was last heard from.
CHARGER_READINGS = (OP_MODE, 96, 100, 103, 120, 121, 124, 130, 132, 136, 150)


class OpMode(IntEnum):
    """https://developer.easee.com/docs/enumerations"""
    OFFLINE = 0
    DISCONNECTED = 1
    AWAITING_START = 2
    CHARGING = 3
    COMPLETED = 4
    ERROR = 5
    READY_TO_CHARGE = 6
    AWAITING_AUTHENTICATION = 7
    DEAUTHENTICATING = 8


@dataclass
class ChargerStatus:
    """Last status known to Easee's cloud, which may be old if the charger is offline."""
    online: bool
    op_mode: int | None
    op_mode_at: datetime | None
    last_heard_at: datetime | None

    def heard_since(self, moment: datetime) -> bool:
        return self.last_heard_at is not None and self.last_heard_at >= moment

    @property
    def unplugged(self) -> bool:
        """True only if the charger itself recently confirmed that no car is connected."""
        return (
            self.online
            and self.op_mode == OpMode.DISCONNECTED
            and self.heard_since(datetime.now(timezone.utc) - READING_MAX_AGE)
        )


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


async def get_charger_status(access_token: str, charger_id: str) -> ChargerStatus:
    """Read the charger's status. Replaces /chargers/{id}/state, which Easee removed in September 2026."""
    url = f"https://api.easee.com/state/{charger_id}/observations"
    ids = ",".join(str(i) for i in (*CHARGER_READINGS, CONNECTED_TO_CLOUD))

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        response = await client.get(
            url, params={"ids": ids}, headers={"Authorization": f"Bearer {access_token}"}
        )
        response.raise_for_status()

    observations = {o["id"]: o for o in response.json()["observations"]}
    op_mode = observations.get(OP_MODE)
    heard = [_parse_time(o["timestamp"]) for i, o in observations.items() if i in CHARGER_READINGS]
    connected = observations.get(CONNECTED_TO_CLOUD, {}).get("value")
    status = ChargerStatus(
        # Accept true, 1 and "true", because Easee's data types vary
        online=str(connected).lower() in ("true", "1")
        and op_mode is not None
        and int(op_mode["value"]) != OpMode.OFFLINE,
        op_mode=int(op_mode["value"]) if op_mode else None,
        op_mode_at=_parse_time(op_mode["timestamp"]) if op_mode else None,
        last_heard_at=max(heard, default=None),
    )
    logger.info("📡 Charger status: %s", status)
    return status


async def get_easee_token_api(email: str, password: str) -> Dict:
    """Authenticate using the official Easee Developer API."""
    auth_url = "https://api.easee.com/api/accounts/login"
    
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        logger.info("🔑 Initiating API login flow...")
        payload = {
            "userName": email,
            "password": password
        }
        
        response = await client.post(auth_url, json=payload)
        
        if response.status_code != 200:
            logger.error("❌ API login failed: %s", response.text)
            response.raise_for_status()
            
        logger.info("✅ API Tokens successfully acquired.")
        return response.json()

async def start_charging(access_token: str, charger_id: str):
    """Send the start charging command to the Easee API."""
    url = f"https://api.easee.com/api/chargers/{charger_id}/commands/start_charging"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json"
    }
    
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        logger.info("⚡ Sending start_charging command to charger %s...", charger_id)
        # Some command endpoints in Easee API just require a POST with empty body
        response = await client.post(url, headers=headers)
        
        if response.status_code not in (200, 202):
            logger.error("❌ Failed to start charging: %s", response.text)
            response.raise_for_status()
            
        logger.info("🔋 Successfully sent start charging command!")
        return response.json() if response.text else {}

async def stop_charging(access_token: str, charger_id: str):
    """Send the stop charging command to the Easee API."""
    url = f"https://api.easee.com/api/chargers/{charger_id}/commands/stop_charging"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json"
    }
    
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        logger.info("🛑 Sending stop_charging command to charger %s...", charger_id)
        # Some command endpoints in Easee API just require a POST with empty body
        response = await client.post(url, headers=headers)
        
        if response.status_code not in (200, 202):
            logger.error("❌ Failed to stop charging: %s", response.text)
            response.raise_for_status()
            
        logger.info("🔌 Successfully sent stop charging command!")
        return response.json() if response.text else {}
