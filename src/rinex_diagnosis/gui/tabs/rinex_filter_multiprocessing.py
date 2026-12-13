"""Pickle-safe, GUI-free worker entry points for RINEX Filter multiprocessing.

The parent prepares navigation files before starting the spawned process pool.
Each task filters exactly one RINEX file and returns its normal result or error.
"""

from __future__ import annotations

from rinex_diagnosis.gui.tabs.rinex_filter import (
    RinexFilterCancelled,
    RinexFilterError,
    filter_rinex_file,
)

_OPTIONS = None
_ATX_DATE_RANGES = None
_CANCEL = None
_PROGRESS = None


def initialize_filter_worker(
    options, atx_date_ranges, cancel_event, progress_array=None,
) -> None:
    """Install plain configuration data and a shared cancellation event.

    ``progress_array`` is an optional shared integer array, one percentage per
    imported file, that the GUI-side thread polls while the jobs run.
    """
    global _OPTIONS, _ATX_DATE_RANGES, _CANCEL, _PROGRESS
    _OPTIONS = options
    _ATX_DATE_RANGES = atx_date_ranges
    _CANCEL = cancel_event
    _PROGRESS = progress_array


def process_filter_task(index: int, path: str):
    """Filter one file; return a picklable (index, status, result) tuple."""
    if _CANCEL is not None and _CANCEL.is_set():
        return index, "canceled", None
    progress = None
    if _PROGRESS is not None:
        def progress(percent: int) -> None:
            _PROGRESS[index] = percent
    try:
        result = filter_rinex_file(
            path, _OPTIONS, _ATX_DATE_RANGES, _CANCEL, progress=progress,
        )
    except RinexFilterCancelled:
        return index, "canceled", None
    except (RinexFilterError, OSError, ValueError) as exc:
        return index, "error", str(exc)
    return index, "ok", result
