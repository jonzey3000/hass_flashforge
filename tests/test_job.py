"""Tests for the job tracker and the Voxelab Aquila Pro."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
import voluptuous as vol
from homeassistant.helpers import entity_registry

from custom_components.flashforge.const import DOMAIN
from custom_components.flashforge.job import JobTracker

from . import init_integration

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

INFO = (
    "CMD M115 Received.\r\nMachine Type: Voxelab Aquila Pro\r\n"
    "Machine Name: My 3D Printer\r\nFirmware: v1.4.6\r\nSN: SN0001\r\n"
    "X: 235 Y: 235 Z: 250\r\nTool Count: 1\r\nStorage: 1\r\nok\r\n"
)
STATUS = (
    "CMD M119 Received.\r\nEndstop: X-max:1 Y-max:0 Z-max:0\r\n"
    "MachineStatus: BUILDING_FROM_SD\r\nMoveMode: MOVING\r\n"
    "Status: S:0 L:0 J:0 F:0\r\nok\r\n"
)
TEMP = "CMD M105 Received.\r\nT0:239 /240 B:80/80\r\nok\r\n"
PROGRESS = "CMD M27 Received.\r\nSD printing byte 12/100\r\nok\r\n"

# First half of the file takes 60 % of the time.
TOTAL = 9000
CURVE = [p * 108 if p <= 50 else 5400 + (p - 50) * 72 for p in range(101)]
HEATING = 300
START = 1_000_000


def simulate(pace=1.0, offline=None, cancel=None, pause=None):  # noqa: ANN001, ANN201
    """Run a print, return the tracker and the (elapsed, end error) samples."""
    job, errors = JobTracker(), []
    job.set_job("Box", CURVE, START - 60)
    paused = pause[1] - pause[0] if pause else 0
    end = START + HEATING + TOTAL * pace + paused
    for elapsed in range(0, int(end - START) + 300, 60):
        now = START + elapsed
        if offline and offline[0] < elapsed < offline[1]:
            job.unreachable(now)
            continue
        printed = elapsed - HEATING
        if pause and elapsed > pause[0]:
            printed -= min(elapsed, pause[1]) - pause[0]
        progress = max(i for i in range(101) if CURVE[i] <= max(printed / pace, 0))
        status = "BUILDING_FROM_SD" if now < end else "READY"
        if pause and pause[0] < elapsed < pause[1]:
            status = "PAUSED"
        if cancel and elapsed > cancel:
            status = "READY"
        job.update(
            status=status, progress=progress, nozzle=240 if printed > 0 else 30, now=now
        )
        if job.end is not None:
            errors.append((elapsed, (job.end - end) / 60))
        if cancel and elapsed > cancel:
            break
    return job, errors


@pytest.mark.parametrize("pace", [0.9, 1.0, 1.15])
def test_end_is_accurate(pace: float) -> None:
    """The end is within 5 minutes for the second half, at any pace."""
    job, errors = simulate(pace)
    assert job.state == "finished"
    assert max(abs(e) for t, e in errors if t > TOTAL / 2) < 5


def test_offline_print_finishes() -> None:
    """A Wi-Fi drop keeps the end, the print is finished when it's back."""
    job, _ = simulate(offline=(5000, 9400))
    assert job.state == "finished"
    assert job.name == "Box"


def test_cancel_is_stopped() -> None:
    """A print that ends early was stopped."""
    assert simulate(cancel=4000)[0].state == "stopped"


def test_pause_moves_the_end() -> None:
    """A pause is not mistaken for slow printing."""
    job, errors = simulate(pause=(3000, 4800))
    assert job.state == "finished"
    assert max(abs(e) for t, e in errors if t > 6500) < 5


def test_print_without_job_has_no_end() -> None:
    """Without a curve the progress rate estimate is used instead."""
    job = JobTracker()
    job.update(status="BUILDING_FROM_SD", progress=5, nozzle=240, now=START)
    assert (job.state, job.end, job.name) == ("printing", None, None)


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_aquila_pro(hass: HomeAssistant, mock_printer_network: MagicMock) -> None:
    """Only sensors, the nozzle temperature is read and a job can be named."""
    net = mock_printer_network
    net.sendInfoRequest.return_value = INFO
    for request, answer in (
        (net.sendStatusRequest, STATUS),
        (net.sendTempRequest, TEMP),
        (net.sendProgressRequest, PROGRESS),
    ):
        request.side_effect = None
        request.return_value = answer
    entry = await init_integration(hass)
    await hass.async_block_till_done()

    registry = entity_registry.async_get(hass)
    entities = entity_registry.async_entries_for_config_entry(registry, entry.entry_id)
    assert {e.domain for e in entities} == {"sensor"}
    ids = {e.unique_id.split("_", 1)[1]: e.entity_id for e in entities}
    assert hass.states.get(ids["extruder_current"]).state == "239.0"
    assert hass.states.get(ids["job_state"]).state == "printing"
    assert hass.states.get(ids["job_end"]).state == "unknown"

    await hass.services.async_call(
        DOMAIN,
        "set_job",
        {"name": "Box", "curve": CURVE, "running": True},
        blocking=True,
    )
    await hass.data[DOMAIN][entry.entry_id].async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(ids["job_state"]).attributes["job_name"] == "Box"
    assert int(hass.states.get(ids["job_remaining"]).state) == pytest.approx(127, abs=2)

    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN, "set_job", {"name": "Box", "curve": [1, 2]}, blocking=True
        )
    net.sendControlRequest.assert_not_called()
    net.sendGetFileNames.assert_not_called()
    assert await hass.config_entries.async_unload(entry.entry_id)
