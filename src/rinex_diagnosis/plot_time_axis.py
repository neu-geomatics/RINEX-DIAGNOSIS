"""Shared epoch-time X axis for plots that span one RINEX file.

The axis runs exactly from the RINEX start epoch to its end epoch. Ticks fall
on round clock times (multiples of a spacing counted from midnight of the
start day); the start and end epochs are always labelled too. Each label
shows the day of year above hh:mm:ss, so files that cross midnight or contain
several days stay unambiguous.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

X_AXIS_LABEL = "Epoch time (day of year / hh:mm:ss)"

# Candidate tick spacings in seconds: 1 s ... 1 day, then whole days.
TICK_STEPS = (
    1, 2, 5, 10, 15, 30,
    60, 120, 300, 600, 900, 1800,
    3600, 7200, 10800, 14400, 21600, 43200,
    86400, 2 * 86400, 5 * 86400, 7 * 86400, 10 * 86400,
    14 * 86400, 30 * 86400, 60 * 86400, 90 * 86400, 180 * 86400, 365 * 86400,
)


@dataclass(frozen=True)
class RinexTimeAxis:
    start: datetime
    end: datetime
    ticks: list[datetime]
    labels: list[str]
    span_text: str

    def apply(self, axis, fontsize=None) -> None:
        """Set limits, ticks and labels on a Matplotlib axis."""
        axis.set_xlim(self.start, self.end)
        axis.set_xticks(self.ticks)
        if fontsize is None:
            axis.set_xticklabels(self.labels)
        else:
            axis.set_xticklabels(self.labels, fontsize=fontsize)


def tick_label(tick: datetime) -> str:
    return f"{tick.timetuple().tm_yday:03d}\n{tick:%H:%M:%S}"


def full_label(tick: datetime) -> str:
    return f"{tick:%Y} DOY {tick.timetuple().tm_yday:03d} {tick:%H:%M:%S}"


def rinex_time_axis(
    start: datetime,
    end: datetime,
    max_intervals: int = 6,
) -> RinexTimeAxis:
    """Return limits, ticks, labels and span text for a RINEX start/end."""
    if end < start:
        start, end = end, start
    span_text = "RINEX start: " + full_label(start) + "    RINEX end: " + full_label(end)

    span = (end - start).total_seconds()
    if span <= 0:
        # A single epoch: keep a small visible window around it.
        return RinexTimeAxis(
            start - timedelta(seconds=30),
            end + timedelta(seconds=30),
            [start],
            [tick_label(start)],
            span_text,
        )

    step = next(
        (value for value in TICK_STEPS if span / value <= max_intervals),
        TICK_STEPS[-1],
    )
    midnight = datetime.combine(start.date(), datetime.min.time())
    index = math.ceil((start - midnight).total_seconds() / step - 1e-9)
    ticks: list[datetime] = []
    while True:
        tick = midnight + timedelta(seconds=index * step)
        if tick > end:
            break
        ticks.append(tick)
        index += 1

    # Always mark the exact start and end; drop round ticks so close to them
    # that the labels would overlap.
    clearance = timedelta(seconds=0.6 * step)
    ticks = [
        tick for tick in ticks
        if tick == start or tick == end
        or (tick - start > clearance and end - tick > clearance)
    ]
    ticks = sorted(set(ticks) | {start, end})
    return RinexTimeAxis(start, end, ticks, [tick_label(tick) for tick in ticks], span_text)
