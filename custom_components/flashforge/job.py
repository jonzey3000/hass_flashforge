"""
Track a print using the slicer's own timing.

The printer reports the percentage of the FILE it has read, which is not the
percentage of the TIME. The set_job service supplies a curve of 101 values, the
slicer seconds at each file percentage, so the end time can be read from it.
"""

from __future__ import annotations

from typing import Any

from .const import STATUS_PAUSED, STATUS_PRINTING

STATE_IDLE = "idle"
STATE_HEATING = "heating"
STATE_PRINTING = "printing"
STATE_PAUSED = "paused"
STATE_FINISHED = "finished"
STATE_STOPPED = "stopped"
JOB_STATES = [
    STATE_IDLE,
    STATE_HEATING,
    STATE_PRINTING,
    STATE_PAUSED,
    STATE_FINISHED,
    STATE_STOPPED,
]

CURVE_POINTS = 101
# A registered job belongs to a print that starts within this time.
JOB_VALID = 6 * 3600
# How long finished/stopped is shown before going back to idle.
RESULT_SHOWN = 12 * 3600
# Slicer seconds to observe before the real pace corrects the estimate.
MIN_PACE_TIME = 1200
MIN_PACE, MAX_PACE = 0.8, 1.5
NOZZLE_HOT = 180
DONE_PROGRESS = 98
DONE_MARGIN = 300
# Give up on a silent printer this long after the expected end.
OVERDUE = 6 * 3600


class JobTracker:
    """State of the current print, times are unix timestamps."""

    def __init__(self) -> None:
        """Initialize."""
        self.data: dict[str, Any] = {"state": STATE_IDLE}

    @property
    def state(self) -> str:
        """State of the job."""
        return self.data["state"]

    @property
    def name(self) -> str | None:
        """Name of the running or last job."""
        return self.data.get("name")

    @property
    def end(self) -> float | None:
        """Expected end, None without a curve or when not printing."""
        return (self.data.get("print") or {}).get("end")

    @property
    def finished(self) -> float | None:
        """When the last job ended."""
        return self.data.get("finished")

    def set_job(self, name: str, curve: list[float], now: float) -> None:
        """Register the job that is about to start."""
        self.data["job"] = {"name": name, "curve": curve, "registered": now}

    def attach_running(self, now: float) -> None:
        """Use the registered job for the print that is already running."""
        if self.data.get("print") and self.data.get("job"):
            self._start(self.data["print"]["progress"], now)

    def _start(self, progress: float, now: float) -> None:
        job = self.data.pop("job", None)
        if job and now - job["registered"] > JOB_VALID:
            job = None
        self.data["print"] = {
            "curve": job["curve"] if job else None,
            "progress": progress,
            "end": None,
            "reference": None,
        }
        self.data["name"] = job["name"] if job else None
        self.data["finished"] = None

    def unreachable(self, now: float) -> None:
        """Keep the job while the printer is offline, it prints from storage."""
        if self.end is not None and now > self.end + OVERDUE:
            self.data.update(state=STATE_IDLE, print=None, name=None)

    def update(
        self, *, status: str | None, progress: float, nozzle: float | None, now: float
    ) -> None:
        """Add a sample from the printer."""
        current = self.data.get("print")
        if status == STATUS_PRINTING:
            if not current or progress < current["progress"] - 1:
                self._start(progress, now)
            self._update_end(self.data["print"], progress, now)
            hot = progress > 0 or (nozzle or 0) >= NOZZLE_HOT
            self.data["state"] = STATE_PRINTING if hot else STATE_HEATING
        elif status == STATUS_PAUSED and current:
            self.data["state"] = STATE_PAUSED
            # The pause must not count as slow printing.
            current["reference"] = None
        elif current:
            done = current["progress"] >= DONE_PROGRESS or (
                current["end"] is not None and now >= current["end"] - DONE_MARGIN
            )
            self.data.update(
                state=STATE_FINISHED if done else STATE_STOPPED,
                finished=now,
                print=None,
            )
        elif now - (self.finished or 0) > RESULT_SHOWN:
            self.data.update(state=STATE_IDLE, name=None, finished=None)

    @staticmethod
    def _update_end(current: dict[str, Any], progress: float, now: float) -> None:
        """Only recalculate when the progress changes, so the end is steady."""
        ticked = progress > current["progress"]
        curve = current["curve"]
        if ticked:
            current["progress"] = progress
        if curve is None or not (ticked or current["end"] is None):
            return
        # Between two steps the exact progress is unknown, assume the middle.
        exact = min(progress if ticked else progress + 0.5, 100)
        index = min(int(exact), CURVE_POINTS - 2)
        done = curve[index] + (curve[index + 1] - curve[index]) * (exact - index)
        pace = 1.0
        if ticked:
            if current["reference"] is None:
                current["reference"] = [now, done]
            else:
                since, start = current["reference"]
                if done - start > MIN_PACE_TIME:
                    pace = max(MIN_PACE, min(MAX_PACE, (now - since) / (done - start)))
        current["end"] = now + (curve[-1] - done) * pace
