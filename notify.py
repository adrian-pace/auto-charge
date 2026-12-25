import asyncio
import logging

import httpx

from config import settings

logger = logging.getLogger(__name__)

RETRY_DELAYS = (0, 5, 30, 120, 300)


async def notify(title: str, message: str, *, success: bool) -> None:
    """Send a notification through ntfy. Never raises: a failed notification is only logged."""
    if not settings.ntfy_topic:
        logger.warning("NTFY_TOPIC is not set, skipping notification: %s: %s", title, message)
        return

    payload = {
        "topic": settings.ntfy_topic,
        "title": title,
        "message": message,
        "tags": ["electric_plug" if success else "warning"],
        "priority": 3 if success else 4,
    }
    headers = {"Authorization": f"Bearer {settings.ntfy_token}"} if settings.ntfy_token else {}
    for delay in RETRY_DELAYS:
        await asyncio.sleep(delay)
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                response = await client.post(settings.ntfy_server, json=payload, headers=headers)
                response.raise_for_status()
            return
        except httpx.HTTPError as e:
            logger.warning("Could not send notification: %r", e)
    logger.error("❌ Gave up sending notification: %s: %s", title, message)
