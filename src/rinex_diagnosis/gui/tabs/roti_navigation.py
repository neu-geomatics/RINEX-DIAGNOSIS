"""Callable broadcast-navigation preparation for the incremental ROTI backend.

Reuse the existing download, orbit, elevation, and GLONASS channel routines.
This stage supplies per-RINEX lookup contexts to ROTI without connecting GUI actions.
"""

import asyncio
import math
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from itertools import islice
from pathlib import Path

from rinex_diagnosis.atxProcessor import DateRange, atxProcessor
from rinex_diagnosis.BasicHandler import get_special_event_record_count
from rinex_diagnosis.CycleSlips import CycleSlips
from rinex_diagnosis.gui.tabs.gnss_visibility_workflow import GnssVisibilityWorkflowMixin
from rinex_diagnosis.gVar import gVar
from rinex_diagnosis.OrbFileMapper import OrbFileMapper
from rinex_diagnosis.ParseEpochLine import RinexUtils
from rinex_diagnosis.RinexNavParser import RinexNavParser
from rinex_diagnosis.zUtil import zUtil


def _day(epoch: datetime) -> datetime:
    return epoch.replace(hour=0, minute=0, second=0, microsecond=0)


@dataclass(frozen=True)
class _ObservationMetadata:
    receiver_position: tuple[float, float, float]
    dates: tuple[datetime, ...]


def _observation_dates(lines: Iterable[str], file_path: str, cancel_event) -> tuple[datetime, ...]:
    """Scan epoch records without copying the body or parsing satellite fields."""
    dates: set[datetime] = set()
    skip_records = 0
    for index, line in enumerate(lines):
        if index % 1024 == 0:
            CycleSlips._throw_if_canceled(cancel_event)
        if skip_records:
            skip_records -= 1
            continue
        if not line.startswith(">"):
            continue
        special_count = get_special_event_record_count(line)
        if special_count is not None:
            skip_records = special_count
            continue
        epoch = RinexUtils.ParseVisibilityEpoch(line)
        if epoch is not None:
            dates.add(_day(epoch.EpochDate))
    CycleSlips._throw_if_canceled(cancel_event)
    if not dates:
        raise ValueError(f"{file_path}: no observation epochs were found.")
    return tuple(sorted(dates))


def _read_observation_metadata(
    file_path: str, cancel_event, observation_data=None
) -> _ObservationMetadata:
    CycleSlips._throw_if_canceled(cancel_event)
    if not 3.0 <= zUtil.GetRinexVersion(file_path) < 5.0:
        raise ValueError(f"{file_path}: a RINEX 3.x/4.x observation file is required.")
    if observation_data is not None:
        lines, index, _, position = observation_data
        dates = _observation_dates(islice(lines, index, None), file_path, cancel_event)
        return _ObservationMetadata(position, dates)
    # Standalone navigation preparation streams the file; computations supply
    # their already loaded data instead, so each RINEX body is read only once.
    position = (0.0, 0.0, 0.0)
    with open(file_path, encoding="utf-8-sig") as reader:
        for line in reader:
            CycleSlips._throw_if_canceled(cancel_event)
            if "APPROX POSITION XYZ" in line:
                parts = line.strip().split()
                if len(parts) >= 4:
                    position = tuple(float(value) for value in parts[:3])
            if "END OF HEADER" in line:
                break
        dates = _observation_dates(reader, file_path, cancel_event)
    return _ObservationMetadata(position, dates)


def _valid_receiver_position(position: tuple[float, float, float]) -> bool:
    return all(math.isfinite(value) for value in position) and any(position)


class _DailyNavigation:
    def __init__(self, file_path: str, glonass_selected: bool, cancel_event) -> None:
        self.file_path = file_path
        self.ephemerides_by_prn: dict[str, list] = {}
        self.glonass_ephemerides_by_prn: dict[str, list] = {}
        CycleSlips._throw_if_canceled(cancel_event)
        for record in RinexNavParser.LoadEphemerides(file_path):
            self.ephemerides_by_prn.setdefault(record.PRN, []).append(record)
        CycleSlips._throw_if_canceled(cancel_event)
        if glonass_selected:
            for record in RinexNavParser.LoadGlonassEphemerides(file_path):
                self.glonass_ephemerides_by_prn.setdefault(record.PRN, []).append(record)
        CycleSlips._throw_if_canceled(cancel_event)
        self.ephemeris_search = CycleSlips._build_ephemeris_search_indices(
            self.ephemerides_by_prn
        )
        self.glonass_search = CycleSlips._build_ephemeris_search_indices(
            self.glonass_ephemerides_by_prn
        )


class RotiNavigationContext:
    """Elevation/cutoff and daily GLONASS PRN/channel lookups for one RINEX."""

    def __init__(
        self,
        file_path: str,
        selected_systems: tuple[str, ...],
        cutoff_input: int | None,
        metadata: _ObservationMetadata,
        navigation_by_date: dict[datetime, _DailyNavigation],
        date_ranges: list[DateRange],
        cancel_event,
    ) -> None:
        self.file_path = file_path
        self.selected_systems = selected_systems
        self.cutoff_input = cutoff_input
        self.receiver_position = metadata.receiver_position
        self.navigation_files = {
            date: data.file_path for date, data in navigation_by_date.items()
        }
        self._navigation_by_date = navigation_by_date
        self._date_range_index = atxProcessor.BuildRangeIndex(date_ranges)
        self._cancel_event = cancel_event

    def satellite_elevation(self, sat_id: str, epoch: datetime) -> float | None:
        """Return elevation in degrees using the existing Cycle Slip calculation."""
        CycleSlips._throw_if_canceled(self._cancel_event)
        satellite = CycleSlips._normalize_satellite_id(sat_id)
        data = self._navigation_by_date.get(_day(epoch))
        if satellite is None or data is None:
            return None
        constellation, block = CycleSlips._resolve_constellation_group_and_block(
            satellite, epoch, self._date_range_index
        )
        if constellation not in self.selected_systems:
            return None
        if not _valid_receiver_position(self.receiver_position):
            return None
        elevation = CycleSlips._satellite_elevation(
            satellite, epoch, self.receiver_position,
            data.ephemerides_by_prn, data.glonass_ephemerides_by_prn, block,
            data.ephemeris_search, data.glonass_search,
        )
        return elevation if elevation is not None and math.isfinite(elevation) else None

    def is_above_cutoff(self, sat_id: str, epoch: datetime) -> bool:
        """No cutoff accepts the record; defined cutoff requires a known elevation."""
        CycleSlips._throw_if_canceled(self._cancel_event)
        if self.cutoff_input is None:
            return True
        elevation = self.satellite_elevation(sat_id, epoch)
        return elevation is not None and elevation >= self.cutoff_input

    def glonass_prn_channels(self, epoch: datetime) -> dict[str, int | None]:
        """Map GLONASS PRNs to daily FDMA channels; None denotes missing data."""
        CycleSlips._throw_if_canceled(self._cancel_event)
        data = self._navigation_by_date.get(_day(epoch))
        if "R" not in self.selected_systems or data is None:
            return {}
        return {
            prn: CycleSlips._glonass_channel(prn, data.glonass_ephemerides_by_prn)
            for prn in data.glonass_ephemerides_by_prn
        }

    def glonass_channel(self, sat_id: str, epoch: datetime) -> int | None:
        """Resolve one normalized PRN using Cycle Slip's first daily record policy."""
        CycleSlips._throw_if_canceled(self._cancel_event)
        satellite = CycleSlips._normalize_satellite_id(sat_id)
        data = self._navigation_by_date.get(_day(epoch))
        if "R" not in self.selected_systems or data is None or satellite is None:
            return None
        return CycleSlips._glonass_channel(satellite, data.glonass_ephemerides_by_prn)


class _NavigationDownloader(GnssVisibilityWorkflowMixin):
    """Use the existing broadcast downloader without creating any GUI state."""

    def __init__(self, cancel_event, progress) -> None:
        self._cancel_event = cancel_event
        self._visibility_state_lock = threading.Lock()
        self._background_progress_value = 0
        self._background_current_process = ""
        self._progress = progress

    def _set_background_state(self, progress=None, message=None) -> None:
        super()._set_background_state(progress, message)
        if self._progress is not None:
            self._progress(progress, message)


_navigation_download_lock = None


def set_roti_navigation_lock(lock) -> None:
    """Install the batch's cross-process lock through the spawn initializer."""
    global _navigation_download_lock
    _navigation_download_lock = lock


async def _prepare_downloads(downloader, folder, dates, cancel):
    lock = _navigation_download_lock
    if lock is None:
        return await downloader.handleSp3(str(folder), sorted(dates))

    def acquire():
        while True:
            CycleSlips._throw_if_canceled(cancel)
            if lock.acquire(timeout=0.1):
                return

    await asyncio.to_thread(acquire)
    try:
        CycleSlips._throw_if_canceled(cancel)
        return await downloader.handleSp3(str(folder), sorted(dates))
    finally:
        lock.release()


async def prepare_roti_navigation_async(
    file_paths: Iterable[str],
    selected_systems: Iterable[str],
    cutoff_input: int | None,
    *,
    cancel_event=None,
    date_ranges: Iterable[DateRange] | None = None,
    progress: Callable[[int | None, str | None], None] | None = None,
    require_elevation: bool = False,
    observation_data: dict[str, tuple] | None = None,
) -> dict[str, RotiNavigationContext]:
    """Prepare navigation for cutoff/GLONASS, or mandatory TurboEdit elevation.

    Each observation date uses its own daily broadcast file in ``navdata``
    beside the RINEX. Existing files/download/decompression and cancellation
    behavior are reused. The returned contexts compute elevations on demand.
    ``progress`` may be called by download threads; it must not update Qt widgets.
    ``require_elevation`` prepares navigation even without cutoff/GLONASS, since
    the reused Loose TurboEdit engine needs elevation for its weighting.
    ``observation_data`` reuses the computation's loaded RINEX lines/header,
    avoiding a second body read. Otherwise, metadata discovery streams the file.
    """
    cancel = cancel_event if cancel_event is not None else threading.Event()
    CycleSlips._throw_if_canceled(cancel)
    systems = tuple(selected_systems)
    if not systems:
        raise ValueError("Select at least one GNSS constellation.")
    if cutoff_input is not None and (type(cutoff_input) is not int or cutoff_input < 0):
        raise ValueError("Cut-Off must be a non-negative integer or None.")
    if cutoff_input is None and "R" not in systems and not require_elevation:
        return {}
    ranges = list(gVar.dateRanges if date_ranges is None else date_ranges)
    paths = list(dict.fromkeys(file_paths))
    if not paths:
        return {}
    if (cutoff_input is not None or require_elevation) and any(
        system in systems for system in ("C2", "C3")
    ):
        if not ranges:
            raise ValueError("BeiDou elevation requires time-valid ANTEX date ranges.")

    metadata_by_file: dict[str, _ObservationMetadata] = {}
    dates_by_folder: dict[Path, set[datetime]] = {}
    for file_path in paths:
        loaded = observation_data.get(file_path) if observation_data is not None else None
        metadata = await asyncio.to_thread(_read_observation_metadata, file_path, cancel, loaded)
        if (cutoff_input is not None or require_elevation) and not _valid_receiver_position(
            metadata.receiver_position
        ):
            raise ValueError(f"{file_path}: valid APPROX POSITION XYZ is required for elevation.")
        metadata_by_file[file_path] = metadata
        dates_by_folder.setdefault(Path(file_path).parent, set()).update(metadata.dates)

    downloader = _NavigationDownloader(cancel, progress)
    for folder, dates in dates_by_folder.items():
        CycleSlips._throw_if_canceled(cancel)
        result = await _prepare_downloads(downloader, folder, dates, cancel)
        if result.FailedDownloads:
            details = "\n".join(
                f"{failure.FileName}: {failure.ErrorMessage}"
                for failure in result.FailedDownloads
            )
            raise FileNotFoundError("ROTI broadcast navigation download failed:\n" + details)

    contexts: dict[str, RotiNavigationContext] = {}
    parsed_by_path: dict[str, _DailyNavigation] = {}
    for file_path, metadata in metadata_by_file.items():
        mapper = OrbFileMapper(str(Path(file_path).parent / "navdata"))
        daily: dict[datetime, _DailyNavigation] = {}
        for date in metadata.dates:
            CycleSlips._throw_if_canceled(cancel)
            nav_path = mapper.GetFileForDate(date)
            if nav_path is None or not Path(nav_path).is_file():
                raise FileNotFoundError(f"Navigation data file not found for {date:%Y-%m-%d}.")
            if nav_path not in parsed_by_path:
                parsed_by_path[nav_path] = await asyncio.to_thread(
                    _DailyNavigation, nav_path, "R" in systems, cancel
                )
            daily[date] = parsed_by_path[nav_path]
        contexts[file_path] = RotiNavigationContext(
            file_path, systems, cutoff_input, metadata, daily, ranges, cancel
        )
    CycleSlips._throw_if_canceled(cancel)
    return contexts
