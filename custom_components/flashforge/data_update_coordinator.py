"""DataUpdateCoordinator for flashforge integration."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from ffpp.Printer import ConnectionStatus, Printer
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    DEFAULT_NAME,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_FAILED_UPDATES,
    SENSOR_ONLY_MODELS,
    STATUS_PAUSED,
    STATUS_PRINTING,
    UPDATE_TIMEOUT,
    UPLOAD_HOLD,
)
from .estimator import PrintTimeEstimator
from .job import JobTracker

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# Files can't be added while printing, so the file list isn't read then.
PRINTING_STATUSES = (STATUS_PRINTING, STATUS_PAUSED)

# The Aquila Pro sends "T0:239 /240", ffpp doesn't expect the space.
EXTRUDER_TEMP = re.compile(r"(T(\d+))\s?:\s?(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)")


def json_copy(data: dict[str, Any]) -> dict[str, Any]:
    """Copy deep enough to notice a changed print."""
    return {k: dict(v) if isinstance(v, dict) else v for k, v in data.items()}


def scan_interval(config_entry: ConfigEntry) -> timedelta:
    """Return the polling interval set in the options."""
    seconds = config_entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
    return timedelta(seconds=seconds)


class FlashForgeDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching FlashForgeprinter data."""

    config_entry: ConfigEntry

    def __init__(
        self, hass: HomeAssistant, printer: Printer, config_entry: ConfigEntry
    ) -> None:
        """Initialize."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DEFAULT_NAME}-{config_entry.entry_id}",
            update_interval=scan_interval(config_entry),
            update_method=self.async_update_data,
        )
        self.config_entry = config_entry
        self.printer = printer
        printer._extruder_temp.regex = EXTRUDER_TEMP  # noqa: SLF001
        self._printer_offline = False
        self.data = {
            "status": None,
        }
        self.failedupdates = 0
        self._files: list[str] = []
        self.estimator = PrintTimeEstimator()
        self.job_remaining: int | None = None
        self.job_end: datetime | None = None
        self.job = JobTracker()
        self._store: Store[dict[str, Any]] = Store(
            hass, 1, f"{DOMAIN}.{config_entry.entry_id}.job"
        )
        self._hold_until = 0.0

    @property
    def sensor_only(self) -> bool:
        """The model has no camera, light or file list."""
        model = (self.printer.machine_type or "").lower()
        return model.startswith(SENSOR_ONLY_MODELS)

    async def async_set_job(
        self, name: str, curve: list[float], *, running: bool
    ) -> None:
        """Register the next print, or name the one that is running."""
        now = dt_util.utcnow().timestamp()
        self.job.set_job(name, curve, now)
        if running:
            self.job.attach_running(now)
        else:
            self._hold_until = now + UPLOAD_HOLD
        await self._store.async_save(self.job.data)
        if running:
            await self.async_request_refresh()

    async def async_update_data(self) -> dict[str, list[str] | str | None]:
        """Update data via API."""
        if dt_util.utcnow().timestamp() < self._hold_until:
            return self.data
        try:
            async with asyncio.timeout(UPDATE_TIMEOUT):
                # The printer firmware stops accepting connections after too
                # many connections and requests, so everything is read in one
                # connection. It's closed afterwards, the printer accepts only
                # one connection and FlashPrint must be able to connect.
                await self.printer.update(disconnect=False)
                if (
                    not self.sensor_only
                    and self.printer.machine_status not in PRINTING_STATUSES
                ):
                    files = await self.printer.network.sendGetFileNames(
                        disconnect=False
                    )
                    self._files = [f.removeprefix("/data/") for f in files or []]
                await self.printer.network.disconnect()
        except (TimeoutError, ConnectionError) as err:
            self.failedupdates += 1
            if self.failedupdates >= MAX_FAILED_UPDATES:
                self.failedupdates = 0
                self.job.unreachable(dt_util.utcnow().timestamp())
                if self.job.end is None:
                    self.job_end = None
                raise UpdateFailed(err) from err
            return await self.async_update_data()

        self.failedupdates = 0
        self._update_job_estimate()
        await self._update_job()

        return {"status": self.printer.machine_status, "files": self._files}

    async def _update_job(self) -> None:
        """Update the job, its curve is more accurate than the progress rate."""
        before = json_copy(self.job.data)
        nozzle = self.printer.extruder_tools.get()
        self.job.update(
            status=self.printer.machine_status,
            progress=self.printer.print_percent or 0.0,
            nozzle=nozzle.now if nozzle else None,
            now=dt_util.utcnow().timestamp(),
        )
        if self.job.data != before:
            await self._store.async_save(self.job.data)
        if self.job.end is not None:
            end = dt_util.utc_from_timestamp(self.job.end + 30)
            self.job_end = end.replace(second=0, microsecond=0)
            self.job_remaining = max(
                0, round((self.job.end - dt_util.utcnow().timestamp()) / 60)
            )

    def _update_job_estimate(self) -> None:
        self.estimator.update(
            status=self.printer.machine_status,
            progress=self.printer.print_percent,
            now=time.monotonic(),
        )
        remaining = self.estimator.remaining
        _LOGGER.debug(
            "Job estimate: status=%r progress=%r remaining=%r",
            self.printer.machine_status,
            self.printer.print_percent,
            remaining,
        )
        if remaining is None:
            self.job_remaining = None
            self.job_end = None
            return
        self.job_remaining = round(remaining / 60)
        end = dt_util.utcnow() + timedelta(seconds=remaining)
        self.job_end = end.replace(second=0, microsecond=0)

    async def async_config_entry_first_refresh(self) -> None:
        """Connect to printer and update with machine info."""
        self.job.data = await self._store.async_load() or self.job.data
        self.printer.connected = ConnectionStatus.DISCONNECTED
        await self.printer.connect()

        return await super().async_config_entry_first_refresh()

    @property
    def device_info(self) -> DeviceInfo:
        """Device info."""
        unique_id = self.config_entry.unique_id or ""
        model = self.printer.machine_type
        name = self.printer.machine_name or self.config_entry.title
        firmware = self.printer.firmware
        sn = self.printer.serial
        mac = self.printer.mac_address

        return DeviceInfo(
            identifiers={(DOMAIN, unique_id)},
            manufacturer="FlashForge",
            model=model,
            name=name,
            sw_version=firmware,
            serial_number=sn,
            hw_version=mac,
        )
