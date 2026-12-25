"""Keeps sending the start command until the charger confirms that the car is charging."""
import asyncio
import json
import logging
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import settings
from easee_api import (
    ChargerStatus,
    OpMode,
    get_charger_status,
    get_easee_token_api,
    start_charging,
)
from notify import notify

logger = logging.getLogger(__name__)

PROBLEMS = {
    OpMode.DISCONNECTED: "The charger reports that no car is plugged in.",
    OpMode.AWAITING_START: "The charger is online but still waiting to start.",
    OpMode.CHARGING: "The last status was charging, but the charger has not confirmed it since the start command.",
    OpMode.COMPLETED: "The charger reports that charging has stopped.",
    OpMode.ERROR: "The charger reports an error.",
    OpMode.READY_TO_CHARGE: "The charger is ready, but the car is not taking power.",
    OpMode.AWAITING_AUTHENTICATION: "The charger is waiting for authentication.",
    OpMode.DEAUTHENTICATING: "The charger is de-authenticating.",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class PendingCharge:
    deadline: str
    first_command_at: str | None = None
    attempts: int = 0
    problem: str = "No status has been received yet."


class ChargeRetry:
    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._pending: PendingCharge | None = None
        self._previous_mode: int | None = None
        self._finishing = False

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> bool:
        """Start the loop. If it is already running, only move its deadline and return False."""
        deadline = (_now() + timedelta(seconds=settings.retry_timeout_seconds)).isoformat()
        if self.running and self._pending and not self._finishing:
            self._pending.deadline = deadline
            self._save()
            return False
        self._launch(PendingCharge(deadline=deadline))
        return True

    def resume(self) -> None:
        """Continue a charge that was pending when the service stopped."""
        try:
            pending = PendingCharge(**json.loads(self._path.read_text()))
            datetime.fromisoformat(pending.deadline)
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError) as e:
            logger.error("❌ Ignoring unreadable state file %s: %r", self._path, e)
            return
        logger.info("🔁 Resuming pending charge")
        self._launch(pending)

    async def cancel(self) -> bool:
        """Stop retrying and forget the pending charge. Returns whether one was pending."""
        was_pending = self._pending is not None
        await self.shutdown()
        self._clear()
        return was_pending

    async def shutdown(self) -> None:
        """Stop the loop but keep the state file, so that a restart resumes it."""
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    def _launch(self, pending: PendingCharge) -> None:
        self._pending = pending
        self._previous_mode = None
        self._finishing = False
        self._save()
        self._task = asyncio.create_task(self._run(pending))

    async def _run(self, pending: PendingCharge) -> None:
        while True:
            # The charger may have acted on the previous command late, so check before sending again
            if pending.attempts and await self._finished(pending):
                return
            if self._remaining(pending) <= 0:
                logger.error("❌ Gave up: %s", pending.problem)
                await self._finish(
                    pending,
                    "Car is not charging",
                    f"Gave up after {pending.attempts} attempts. {pending.problem}",
                    success=False,
                )
                return

            await self._send_start(pending)
            await self._sleep(pending, settings.check_delay_seconds)
            if await self._finished(pending):
                return
            await self._sleep(
                pending, max(0, settings.retry_interval_seconds - settings.check_delay_seconds)
            )

    def _remaining(self, pending: PendingCharge) -> float:
        return (datetime.fromisoformat(pending.deadline) - _now()).total_seconds()

    async def _sleep(self, pending: PendingCharge, seconds: float) -> None:
        await asyncio.sleep(max(0, min(seconds, self._remaining(pending))))

    async def _send_start(self, pending: PendingCharge) -> None:
        # Saved before sending: a crash must not hide that a command may have gone out
        pending.attempts += 1
        pending.first_command_at = pending.first_command_at or _now().isoformat()
        self._save()
        logger.info("⚡ Start attempt %d", pending.attempts)
        try:
            token = await self._token()
            await start_charging(token, settings.easee_charger_id)
        except Exception as e:
            logger.warning("Start attempt %d failed: %r", pending.attempts, e)

    async def _finished(self, pending: PendingCharge) -> bool:
        """Check the charger, and end the loop if the outcome is certain."""
        try:
            status = await get_charger_status(await self._token(), settings.easee_charger_id)
        except Exception as e:
            logger.warning("Could not read the charger status: %r", e)
            self._previous_mode = None
            pending.problem = "The charger status could not be read from Easee."
            self._save()
            return False

        mode = status.op_mode if status.online else None
        # Seen on two checks in a row, so not just an old value shown as the charger reconnects
        repeated = mode is not None and mode == self._previous_mode
        self._previous_mode = mode
        commanded_at = datetime.fromisoformat(pending.first_command_at or _now().isoformat())

        if mode == OpMode.CHARGING and status.heard_since(commanded_at):
            await self._finish(
                pending,
                "Car is charging", f"Confirmed by the charger, attempts: {pending.attempts}.", success=True
            )
            return True
        if mode == OpMode.COMPLETED and (repeated or _changed_since(status, commanded_at)):
            await self._finish(
                pending,
                "Car has finished charging",
                "The charger reports charging as completed, so the car is probably full.",
                success=True,
            )
            return True
        # Also heard from since the first command, because a charger that has just reconnected
        # can still show the "disconnected" from before the car was plugged in
        if status.unplugged and repeated and status.heard_since(commanded_at):
            await self._finish(
                pending,
                "Car is not plugged in",
                "The charger is online and reports that no car is connected. Stopped trying.",
                success=False,
            )
            return True

        pending.problem = (
            PROBLEMS.get(mode, f"The charger reports an unknown status ({mode}).")
            if mode is not None
            else "The charger is offline."
        )
        logger.info("⏳ Not charging yet: %s", pending.problem)
        self._save()
        return False

    async def _finish(self, pending: PendingCharge, title: str, message: str, *, success: bool) -> None:
        # Cleared after notifying: a restart in between checks again rather than losing the result
        self._finishing = True
        await notify(title, message, success=success)
        # A new start may have replaced this charge while the notification was being sent
        if self._pending is pending:
            self._clear()

    async def _token(self) -> str:
        tokens = await get_easee_token_api(settings.easee_email, settings.easee_password)
        return tokens["accessToken"]

    @property
    def _path(self) -> Path:
        return Path(settings.state_file)

    def _save(self) -> None:
        if self._pending is None:
            return
        temporary = self._path.with_name(self._path.name + ".tmp")
        try:
            temporary.write_text(json.dumps(asdict(self._pending)))
            os.replace(temporary, self._path)
        except OSError as e:
            # Keep trying to charge. Only surviving a restart is lost.
            logger.error("❌ Could not save the pending charge: %r", e)

    def _clear(self) -> None:
        self._pending = None
        try:
            self._path.unlink(missing_ok=True)
        except OSError as e:
            logger.error("❌ Could not remove the state file: %r", e)


def _changed_since(status: ChargerStatus, moment: datetime) -> bool:
    return status.op_mode_at is not None and status.op_mode_at >= moment
