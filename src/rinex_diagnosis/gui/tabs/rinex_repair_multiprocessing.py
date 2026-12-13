"""Pickle-safe CPU worker entry points for the RINEX Repair GUI.

No Qt imports or widgets are used by these spawned processes.  Each task owns
exactly one RINEX file; ANTEX data and cancellation state are installed once per
worker process by ProcessPoolExecutor's initializer.
"""

from __future__ import annotations

from rinex_diagnosis.atxProcessor import atxProcessor
from rinex_diagnosis.gui.tabs.rinex_repair import (
    RinexRepairCancelled,
    repair_broken_observations,
)

_ATX_INDEX = None
_ATX_PRNS = None
_CANCEL = None
_PROGRESS = None


def initialize_repair_worker(
    atx_date_ranges, cancel_event, atx_prns=None, progress_array=None,
) -> None:
    """Initialize each child with data, never QObject or GUI references.

    ``progress_array`` is an optional shared integer array, one percentage per
    imported file, that the GUI-side thread polls while the jobs run.
    """
    global _ATX_INDEX, _ATX_PRNS, _CANCEL, _PROGRESS
    _ATX_INDEX = atxProcessor.BuildRangeIndex(atx_date_ranges) if atx_date_ranges else None
    _ATX_PRNS = atx_prns
    _CANCEL = cancel_event
    _PROGRESS = progress_array


def process_repair_task(index: int, path: str):
    """Run one RINEX repair and return a serializable result/error tuple."""
    if _CANCEL is not None and _CANCEL.is_set():
        return index, "canceled", None
    progress = None
    if _PROGRESS is not None:
        def progress(percent: int) -> None:
            _PROGRESS[index] = percent
    try:
        result = repair_broken_observations(
            path, _CANCEL, _ATX_INDEX, atx_prns=_ATX_PRNS, progress=progress,
        )
    except RinexRepairCancelled:
        return index, "canceled", None
    except Exception as exc:
        return index, "error", str(exc)
    return index, "ok", result
