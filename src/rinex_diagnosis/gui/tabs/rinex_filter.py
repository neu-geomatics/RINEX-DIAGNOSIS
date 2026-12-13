"""Backend helpers and file filtering for the RINEX Filter module."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from rinex_diagnosis.atxProcessor import DateRange, atxProcessor
from rinex_diagnosis.BasicHandler import (
    ProcessingCanceled,
    get_special_event_record_count,
)
from rinex_diagnosis.CycleSlips import CycleSlips
from rinex_diagnosis.OrbFileMapper import OrbFileMapper
from rinex_diagnosis.ParseEpochLine import RinexUtils
from rinex_diagnosis.RinexNavParser import RinexNavParser
from rinex_diagnosis.rinex.file_info import (
    RinexFileError,
    inspect_observation_file,
)


class RinexFilterError(Exception):
    """Raised when a RINEX file cannot be filtered safely."""


class RinexFilterCancelled(Exception):
    """Raised when filtering is canceled by the user."""


@dataclass(frozen=True)
class RinexFilterOptions:
    """Validated filtering selections collected from the RINEX Filter GUI."""

    cutoff_enabled: bool
    cutoff_degrees: int | None
    gnss_filter_enabled: bool
    gnss_systems: tuple[str, ...]


@dataclass(frozen=True)
class RinexFilterResult:
    """Outcome of filtering one observation file."""

    source_path: Path
    output_path: Path | None
    skipped: bool
    skip_reason: str | None
    epochs_processed: int
    satellites_removed_cutoff: int
    satellites_removed_gnss: int
    satellites_kept: int
    elevations_unavailable: int


_SATELLITE_RECORD_RE = re.compile(r"^[A-Z][0-9]{2}")
_GNSS_NAME_TO_CODE = {
    "GPS": "G",
    "GLONASS": "R",
    "GALILEO": "E",
    "QZSS": "J",
    "IRNSS": "I",
}


def build_filter_options(
    *,
    cutoff_enabled: bool,
    cutoff_text: str,
    gnss_filter_enabled: bool,
    selected_systems: list[str],
) -> RinexFilterOptions:
    """Validate GUI selections and return immutable filter options."""

    cutoff_degrees: int | None = None
    if cutoff_enabled:
        text = cutoff_text.strip()
        if not text:
            raise ValueError("Enter a cut-off angle between 0 and 90 degrees.")

        try:
            cutoff_degrees = int(text)
        except ValueError as exc:
            raise ValueError(
                "Cut-off angle must be an integer between 0 and 90 degrees."
            ) from exc

        if not 0 <= cutoff_degrees <= 90:
            raise ValueError("Cut-off angle must be between 0 and 90 degrees.")

    systems = tuple(selected_systems) if gnss_filter_enabled else ()
    if gnss_filter_enabled and not systems:
        raise ValueError("Select at least one GNSS constellation for removing.")

    return RinexFilterOptions(
        cutoff_enabled=cutoff_enabled,
        cutoff_degrees=cutoff_degrees,
        gnss_filter_enabled=gnss_filter_enabled,
        gnss_systems=systems,
    )


def _throw_if_canceled(cancel_event) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise RinexFilterCancelled()


def _line_without_ending(line: str) -> str:
    return line.rstrip("\r\n")


def _split_file_preserving_endings(path: Path) -> tuple[list[str], bool]:
    data = path.read_bytes()
    has_utf8_bom = data.startswith(b"\xef\xbb\xbf")

    if has_utf8_bom:
        data = data[3:]

    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        text = data.decode("utf-8", errors="replace")

    return text.splitlines(keepends=True), has_utf8_bom


def _write_file_preserving_bom(
    path: Path,
    lines: list[str],
    has_utf8_bom: bool,
) -> None:
    payload = "".join(lines).encode("utf-8")
    if has_utf8_bom:
        payload = b"\xef\xbb\xbf" + payload
    path.write_bytes(payload)


def _header_details(
    lines: list[str],
) -> tuple[int, tuple[float, float, float] | None]:
    end_header_index: int | None = None
    receiver_position: tuple[float, float, float] | None = None

    for index, raw_line in enumerate(lines):
        line = _line_without_ending(raw_line)

        if "APPROX POSITION XYZ" in line:
            values = line[:60].split()
            if len(values) >= 3:
                try:
                    position = tuple(float(value) for value in values[:3])
                except ValueError:
                    position = None

                if (
                    position is not None
                    and all(math.isfinite(value) for value in position)
                    and math.sqrt(sum(value * value for value in position)) > 1.0
                ):
                    receiver_position = (
                        position[0],
                        position[1],
                        position[2],
                    )

        if "END OF HEADER" in line:
            end_header_index = index + 1
            break

    if end_header_index is None:
        raise RinexFilterError("END OF HEADER record was not found.")

    return end_header_index, receiver_position


def has_usable_approx_position(source_path: str | Path) -> bool:
    """Return whether the RINEX header contains usable ECEF coordinates."""

    path = Path(source_path)
    try:
        lines, _ = _split_file_preserving_endings(path)
        _, receiver_position = _header_details(lines)
    except (OSError, RinexFilterError):
        return False
    return receiver_position is not None


def _first_normal_epoch(
    lines: list[str],
    start_index: int,
    cancel_event=None,
) -> datetime | None:
    index = start_index

    while index < len(lines):
        _throw_if_canceled(cancel_event)
        line = _line_without_ending(lines[index])

        if not line.startswith(">"):
            index += 1
            continue

        special_count = get_special_event_record_count(line)
        if special_count is not None:
            index += special_count + 1
            continue

        epoch = RinexUtils.ParseVisibilityEpoch(line)
        if epoch is not None:
            return epoch.EpochDate

        index += 1

    return None


def _load_navigation(
    source_path: Path,
    first_epoch: datetime,
    cancel_event=None,
) -> tuple[dict[str, list], dict[str, list], dict, dict]:
    _throw_if_canceled(cancel_event)

    nav_folder = source_path.parent / "navdata"
    mapper = OrbFileMapper(str(nav_folder))
    nav_file = mapper.GetFileForDate(first_epoch)

    if not nav_file or not Path(nav_file).is_file():
        raise RinexFilterError(
            "Navigation data file not found for "
            + first_epoch.strftime("%Y-%m-%d")
            + "."
        )

    try:
        ephemerides = RinexNavParser.LoadEphemerides(nav_file)
        _throw_if_canceled(cancel_event)
        glonass_ephemerides = RinexNavParser.LoadGlonassEphemerides(nav_file)
    except (OSError, ValueError, IndexError) as exc:
        raise RinexFilterError(
            f"Unable to read broadcast navigation data: {exc}"
        ) from exc

    ephemerides_by_prn: dict[str, list] = {}
    for eph in ephemerides:
        ephemerides_by_prn.setdefault(eph.PRN, []).append(eph)

    glonass_by_prn: dict[str, list] = {}
    for eph in glonass_ephemerides:
        glonass_by_prn.setdefault(eph.PRN, []).append(eph)

    ephemeris_search = CycleSlips._build_ephemeris_search_indices(
        ephemerides_by_prn
    )
    glonass_search = CycleSlips._build_ephemeris_search_indices(
        glonass_by_prn
    )

    return (
        ephemerides_by_prn,
        glonass_by_prn,
        ephemeris_search,
        glonass_search,
    )


def _satellite_id(line: str) -> str | None:
    content = _line_without_ending(line)
    if not _SATELLITE_RECORD_RE.match(content):
        return None
    return content[:3]


def _beidou_block(
    sat_id: str,
    epoch: datetime,
    atx_date_ranges: list[DateRange] | None,
) -> str | None:
    if not sat_id.startswith("C") or not atx_date_ranges:
        return None
    return atxProcessor.GetCorrespondingBlock(
        atx_date_ranges,
        epoch,
        sat_id,
    )


def _is_gnss_removal_target(
    sat_id: str,
    epoch: datetime,
    selected_systems: set[str],
    atx_date_ranges: list[DateRange] | None,
) -> bool:
    if not selected_systems:
        return False

    for name, code in _GNSS_NAME_TO_CODE.items():
        if name in selected_systems and sat_id.startswith(code):
            return True

    if sat_id.startswith("C"):
        block = _beidou_block(sat_id, epoch, atx_date_ranges)
        block_upper = block.upper() if block else ""

        if "BEIDOU-2" in selected_systems and "BEIDOU-2" in block_upper:
            return True
        if "BEIDOU-3" in selected_systems and "BEIDOU-3" in block_upper:
            return True

    return False


def _replace_satellite_count(raw_epoch_line: str, satellite_count: int) -> str:
    ending = ""
    if raw_epoch_line.endswith("\r\n"):
        ending = "\r\n"
    elif raw_epoch_line.endswith("\n"):
        ending = "\n"
    elif raw_epoch_line.endswith("\r"):
        ending = "\r"

    content = _line_without_ending(raw_epoch_line)
    if len(content) < 35:
        raise RinexFilterError("Malformed RINEX epoch line encountered.")

    return content[:32] + f"{satellite_count:3d}" + content[35:] + ending


def _filter_gnss_header(
    records: list[str], removed_systems: set[str], removed_prns: set[str], kept_prns: set[str],
) -> list[str]:
    """Remove constellation metadata, keeping each header continuation block together."""
    system_labels = {
        "SYS / # / OBS TYPES", "SYS / SCALE FACTOR", "SYS / PHASE SHIFT",
        "SYS / PHASE SHIFTS", "SYS / DCBS APPLIED", "SYS / PCVS APPLIED",
        "ANTENNA: PHASECENTER",
    }
    filtered = []
    index = 0
    while index < len(records):
        line = records[index]
        label = line[60:80].strip()
        end = index + 1
        prefix_width = 1 if label in system_labels else 6 if label == "PRN / # OF OBS" else 0
        if prefix_width:
            while (end < len(records) and records[end][60:80].strip() == label
                   and not records[end][:prefix_width].strip()):
                end += 1
        group = records[index:end]
        index = end
        if label in system_labels and line[:1] in removed_systems:
            continue
        if label.startswith("GLONASS ") and "R" in removed_systems:
            continue
        if label == "PRN / # OF OBS":
            prn = line[:6].strip()
            if prn[:1] in removed_systems or prn in removed_prns:
                continue
        if label in {"SYS / PHASE SHIFT", "SYS / PHASE SHIFTS"}:
            satellites = [prn for row in group for prn in row[18:60].split()]
            retained = [prn for prn in satellites if prn not in removed_prns]
            if retained != satellites:
                # Do not turn an empty satellite-specific correction into the
                # RINEX count-zero meaning "all satellites of this system".
                if not retained:
                    continue
                ending = line[len(_line_without_ending(line)):]
                group = []
                for offset in range(0, len(retained), 10):
                    prefix = line[:16] + f"{len(retained):02d}" if offset == 0 else " " * 18
                    payload = prefix + "".join(" " + prn for prn in retained[offset:offset + 10])
                    group.append(payload.ljust(60) + line[60:].rstrip("\r\n") + ending)
        if label == "# OF SATELLITES":
            group = [f"{len(kept_prns):6d}" + line[6:]]
        filtered.extend(group)

    declared = {row[:1] for row in filtered
                if row[60:80].strip() == "SYS / # / OBS TYPES" and row[:1].strip()}
    if declared:
        system = next(iter(declared)) if len(declared) == 1 else "M"
        for index, line in enumerate(filtered):
            if line[60:80].strip() == "RINEX VERSION / TYPE" and line[40:41] != system:
                filtered[index] = line[:40] + system.ljust(20) + line[60:]
    return filtered


def _progress_reporter(progress, total, first, last):
    """Map positions 0..total onto first..last percent; report only rising values."""
    if progress is None:
        return None
    total = max(total, 1)
    reported = first - 1

    def report(position):
        nonlocal reported
        percent = first + min(position, total) * (last - first) // total
        if percent > reported:
            reported = percent
            progress(percent)

    return report


def _output_path(source_path: Path, cutoff_degrees: int | None) -> Path:
    if cutoff_degrees is None:
        return source_path.with_name(f"{source_path.stem}_gnss_filtered.rnx")
    return source_path.with_name(
        f"{source_path.stem}_cutoff_{cutoff_degrees}.rnx"
    )


def filter_rinex_file(
    source_path: str | Path,
    options: RinexFilterOptions,
    atx_date_ranges: list[DateRange] | None = None,
    cancel_event=None,
    *,
    progress: Callable[[int], None] | None = None,
) -> RinexFilterResult:
    """Create a filtered RINEX while leaving the source file untouched.

    For normal observation epochs, complete satellite observation records are
    removed when their elevation is below the selected cut-off.  Continuation
    lines belonging to a rejected satellite are removed together with its
    first record line.  If the optional GNSS-removal filter is active, those
    selected constellations are removed before the elevation test; the cut-off
    is then applied to all remaining constellations.

    ``progress`` optionally receives rising whole percentages: 0-95 while the
    observation epochs are filtered and 99 once the output is written.  The
    caller marks a returned result as 100.
    """

    source = Path(source_path)
    _throw_if_canceled(cancel_event)

    if not source.is_file():
        raise RinexFilterError(f"Observation file not found: {source}")

    suffix = source.suffix.casefold()
    if suffix == ".crx" or re.fullmatch(r"\.\d{2}d", suffix, re.I):
        raise RinexFilterError(
            "Compact RINEX must be converted to ordinary RINEX before filtering."
        )

    try:
        inspect_observation_file(source)
    except RinexFileError as exc:
        raise RinexFilterError(str(exc)) from exc

    if not options.cutoff_enabled and not options.gnss_filter_enabled:
        raise RinexFilterError("Enable Cut-off Filter or GNSS Filter for removing.")
    if options.cutoff_enabled and options.cutoff_degrees is None:
        raise RinexFilterError(
            "Cut-off Filter must be enabled and a cut-off angle must be specified."
        )

    lines, has_utf8_bom = _split_file_preserving_endings(source)
    start_index, receiver_position = _header_details(lines)

    if options.cutoff_enabled and receiver_position is None:
        return RinexFilterResult(
            source_path=source,
            output_path=None,
            skipped=True,
            skip_reason='APPROX POSITION XYZ is not available in the RINEX header.',
            epochs_processed=0,
            satellites_removed_cutoff=0,
            satellites_removed_gnss=0,
            satellites_kept=0,
            elevations_unavailable=0,
        )

    first_epoch = _first_normal_epoch(lines, start_index, cancel_event)
    if first_epoch is None:
        raise RinexFilterError("No normal observation epoch was found.")

    if options.cutoff_enabled:
        (
            ephemerides_by_prn,
            glonass_by_prn,
            ephemeris_search,
            glonass_search,
        ) = _load_navigation(source, first_epoch, cancel_event)

    selected_systems = (
        set(options.gnss_systems) if options.gnss_filter_enabled else set()
    )
    cutoff = options.cutoff_degrees if options.cutoff_enabled else None

    filtered_lines: list[str] = lines[:start_index]
    header_blocks = [(0, start_index, False)]
    removed_prns: set[str] = set()
    kept_prns: set[str] = set()
    remaining_gnss_systems: set[str] = set()
    epochs_processed = 0
    removed_cutoff = 0
    removed_gnss = 0
    kept_satellites = 0
    elevations_unavailable = 0
    report = _progress_reporter(progress, len(lines) - start_index, 0, 95)

    index = start_index
    while index < len(lines):
        _throw_if_canceled(cancel_event)
        raw_line = lines[index]
        line = _line_without_ending(raw_line)

        if not line.startswith(">"):
            filtered_lines.append(raw_line)
            index += 1
            continue

        if report is not None:
            report(index - start_index)

        special_count = get_special_event_record_count(line)
        if special_count is not None:
            end = min(len(lines), index + special_count + 1)
            if options.gnss_filter_enabled and line[31:32] in {"3", "4"}:
                header_blocks.append((len(filtered_lines), len(filtered_lines) + end - index, True))
            filtered_lines.extend(lines[index:end])
            index = end
            continue

        epoch_info = RinexUtils.ParseVisibilityEpoch(line)
        if epoch_info is None:
            raise RinexFilterError("Malformed RINEX epoch line encountered.")

        block_end = index + 1
        while block_end < len(lines):
            if _line_without_ending(lines[block_end]).startswith(">"):
                break
            block_end += 1

        epoch_block = lines[index + 1 : block_end]
        record_starts = [
            offset
            for offset, satellite_line in enumerate(epoch_block)
            if _satellite_id(satellite_line) is not None
        ]

        if len(record_starts) != epoch_info.SatelliteCount:
            raise RinexFilterError(
                "Observation record count does not match the epoch satellite count "
                f"at {epoch_info.EpochDate:%Y-%m-%d %H:%M:%S}."
            )

        kept_records: list[str] = []
        leading_lines = (
            epoch_block[: record_starts[0]] if record_starts else epoch_block
        )
        kept_records.extend(leading_lines)
        kept_count = 0

        for record_number, start in enumerate(record_starts):
            _throw_if_canceled(cancel_event)
            end = (
                record_starts[record_number + 1]
                if record_number + 1 < len(record_starts)
                else len(epoch_block)
            )
            record_lines = epoch_block[start:end]
            sat_id = _satellite_id(record_lines[0])
            if sat_id is None:
                raise RinexFilterError("Malformed satellite observation record.")

            if _is_gnss_removal_target(
                sat_id,
                epoch_info.EpochDate,
                selected_systems,
                atx_date_ranges,
            ):
                removed_gnss += 1
                removed_prns.add(sat_id)
                continue

            remaining_gnss_systems.add(sat_id[:1])
            if cutoff is not None:
                block = _beidou_block(sat_id, epoch_info.EpochDate, atx_date_ranges)
                elevation = CycleSlips._satellite_elevation(
                    sat_id, epoch_info.EpochDate, receiver_position,
                    ephemerides_by_prn, glonass_by_prn, block, ephemeris_search, glonass_search,
                )
                # Preserve records when elevation cannot be determined.
                if elevation is None or not math.isfinite(elevation):
                    elevations_unavailable += 1
                elif elevation < cutoff:
                    removed_cutoff += 1
                    continue

            kept_records.extend(record_lines)
            kept_prns.add(sat_id)
            kept_count += 1
            kept_satellites += 1

        filtered_lines.append(_replace_satellite_count(raw_line, kept_count))
        filtered_lines.extend(kept_records)
        epochs_processed += 1
        index = block_end

    if report is not None:
        report(len(lines) - start_index)

    if options.gnss_filter_enabled:
        removed_systems = {code for name, code in _GNSS_NAME_TO_CODE.items()
                           if name in selected_systems}
        # BDS-2 and BDS-3 share C header records. Preserve those declarations
        # whenever a BeiDou satellite survives the GNSS-removal selection.
        if selected_systems & {"BEIDOU-2", "BEIDOU-3"} and "C" not in remaining_gnss_systems:
            removed_systems.add("C")
        for start, end, is_event in reversed(header_blocks):
            _throw_if_canceled(cancel_event)
            header = filtered_lines[start + int(is_event):end]
            cleaned = _filter_gnss_header(
                header, removed_systems, removed_prns - kept_prns, kept_prns,
            )
            if is_event:
                cleaned.insert(0, _replace_satellite_count(filtered_lines[start], len(cleaned)))
            filtered_lines[start:end] = cleaned

    output = _output_path(source, cutoff)
    temp_output = output.with_name(output.name + ".tmp")

    try:
        _throw_if_canceled(cancel_event)
        _write_file_preserving_bom(temp_output, filtered_lines, has_utf8_bom)
        _throw_if_canceled(cancel_event)
        temp_output.replace(output)
    except RinexFilterCancelled:
        try:
            temp_output.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    except OSError as exc:
        try:
            temp_output.unlink(missing_ok=True)
        except OSError:
            pass
        raise RinexFilterError(f"Unable to write filtered RINEX: {exc}") from exc

    if progress is not None:
        progress(99)

    return RinexFilterResult(
        source_path=source,
        output_path=output,
        skipped=False,
        skip_reason=None,
        epochs_processed=epochs_processed,
        satellites_removed_cutoff=removed_cutoff,
        satellites_removed_gnss=removed_gnss,
        satellites_kept=kept_satellites,
        elevations_unavailable=elevations_unavailable,
    )
