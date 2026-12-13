"""Remove malformed observation records and unexpected out-of-epoch data.

This scanner uses the same SYS / # / OBS TYPES and 16-column observation
layout as the Epoch Availability parser. It preserves legitimate RINEX
special events (including flag-4 header updates). The original header is
preserved byte-for-byte except that missing APPROX POSITION XYZ and
missing/incomplete GLONASS SLOT / FRQ # records can be repaired from
broadcast navigation data.
Unexpected
header-style statistics or other records outside a valid epoch or event are
removed; malformed epoch markers are not reinterpreted as observations.
Original file bytes are never modified. Clean files are not copied.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Event
from typing import BinaryIO, Callable

from rinex_diagnosis.atxProcessor import DateRange, atxProcessor
from rinex_diagnosis.OrbFileMapper import OrbFileMapper
from rinex_diagnosis.rinex.observation_bounds import (
    DOPPLER_RANGE as _DOPPLER_RANGE,
    EXEMPT_SATELLITES as _OUT_OF_RANGE_EXEMPT_SATS,
    OBSERVATION_RANGES as _OBSERVATION_RANGES,
    observation_bounds,
    phase_within_bounds,
)
from rinex_diagnosis.RinexNavParser import RinexNavParser


class RinexRepairError(Exception):
    """File is unsupported or cannot safely be repaired."""


class RinexRepairCancelled(Exception):
    """Processing was terminated before a repaired file was published."""


# RINEX 3/4 satellite IDs have one GNSS identifier and a two-digit PRN.
# PRN 00 is never a satellite observation record. Check declared systems
# rather than applying present-day PRN limits that might reject future PRNs.
_SATELLITE_ID = re.compile(rb"[GREJCIS][0-9]{2}\Z")
_NUMBER = re.compile(rb"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[EeDd][+-]?\d+)?\Z")

_CLIGHT = 299_792_458.0
_OMGE = 7.2921151467e-5
_MU_GPS = 3.9860050e14
_GPS_MAX_TOE_AGE = 7200.0 + 1.0
_SPP_MAX_ITERATIONS = 10
_SPP_CONVERGENCE = 1.0e-4

# RINEX header records are permitted before END OF HEADER and in the
# *declared* records of a valid special event (not as free-standing body
# lines). Keep the label check exact to avoid rejecting observations merely
# because their measurements happen to contain header-like text.
_HEADER_LABELS = frozenset({
    b"RINEX VERSION / TYPE", b"PGM / RUN BY / DATE", b"COMMENT",
    b"MARKER NAME", b"MARKER NUMBER", b"MARKER TYPE",
    b"OBSERVER / AGENCY", b"REC # / TYPE / VERS", b"ANT # / TYPE",
    b"APPROX POSITION XYZ", b"ANTENNA: DELTA H/E/N",
    b"ANTENNA: DELTA X/Y/Z", b"ANTENNA: PHASECENTER",
    b"ANTENNA: B.SIGHT XYZ", b"ANTENNA: ZERODIR AZI",
    b"ANTENNA: ZERODIR XYZ", b"CENTER OF MASS: XYZ",
    b"SYS / # / OBS TYPES", b"SYS / PHASE SHIFT",
    b"SYS / DCBS APPLIED", b"SYS / PCVS APPLIED",
    b"SYS / SCALE FACTOR", b"SYS / PHASE SHIFTS",
    b"SIGNAL STRENGTH UNIT", b"INTERVAL", b"TIME OF FIRST OBS",
    b"TIME OF LAST OBS", b"RCV CLOCK OFFS APPL", b"LEAP SECONDS",
    b"GLONASS SLOT / FRQ #", b"GLONASS COD/PHS/BIS",
    b"# OF SATELLITES", b"PRN / # OF OBS", b"END OF HEADER",
})


@dataclass(frozen=True)
class RepairedEpoch:
    offset: int
    original_count: int
    retained_count: int
    log_line: str
    structural: bool = True


@dataclass(frozen=True)
class RepairResult:
    repaired: bool
    output_path: Path | None = None
    log_path: Path | None = None
    affected_epochs: int = 0
    structural_repairs: bool = False
    out_of_range_epochs: int = 0
    approx_position_missing: bool = False
    approx_position_fixed: bool = False
    approx_position_message: str = ""
    glonass_frequency_missing: bool = False
    glonass_frequency_fixed: bool = False
    glonass_frequency_message: str = ""
    time_interval_missing: bool = False
    time_interval_fixed: bool = False
    time_interval_message: str = ""
    duplicate_epochs: int = 0
    undefined_antex_records: int = 0


@dataclass
class _Epoch:
    offset: int
    header: bytes
    declared: int
    good_count: int = 0
    broken: bool = False
    satellites: set[bytes] = field(default_factory=set)
    date: datetime | None = None
    out_of_range: bool = False
    out_of_range_satellites: list[bytes] = field(default_factory=list)
    collect_spp: bool = False
    gps_pseudoranges: list[tuple[str, float]] = field(default_factory=list)
    invalid_records: bool = False
    observation_signatures: list[bytes] = field(default_factory=list)
    undefined_antex_count: int = 0


@dataclass(frozen=True)
class _UndefinedAntexRecord:
    epoch_offset: int
    epoch_header: bytes
    satellite: bytes


@dataclass(frozen=True)
class _EpochCandidate:
    offset: int
    end: int
    header: bytes
    valid: bool
    signature: bytes
    gps_pseudoranges: tuple[tuple[str, float], ...]


@dataclass(frozen=True)
class _DuplicateEpoch:
    removed: _EpochCandidate
    kept_offset: int
    reason: str


@dataclass
class _UnexpectedBlock:
    first_line: int
    last_line: int
    previous_epoch: str | None
    has_header_metadata: bool = False


@dataclass(frozen=True)
class _HeaderInfo:
    types: "_ObservationTypes"
    end_line_number: int
    end_header_offset: int
    rinex_system: bytes
    approx_position_present: bool
    approx_insertion_offset: int
    glonass_frequency_present: bool
    glonass_frequency_insertion_offset: int
    glonass_frequency_records: tuple[tuple[int, bytes], ...]
    interval_present: bool
    interval_offset: int | None
    interval_after_offset: int | None
    time_first_present: bool
    time_first_offset: int | None
    time_first_after_offset: int | None
    time_first_system: bytes | None
    time_last_present: bool
    time_last_offset: int | None
    time_last_after_offset: int | None
    time_last_system: bytes | None
    newline: bytes


@dataclass(frozen=True)
class _ApproxPositionRepair:
    missing: bool
    fixed: bool = False
    insertion_offset: int | None = None
    line: bytes | None = None
    message: str = ""


@dataclass(frozen=True)
class _GlonassFrequencyRepair:
    missing: bool
    fixed: bool = False
    insertion_offset: int | None = None
    lines: tuple[bytes, ...] = ()
    remove_offsets: frozenset[int] = frozenset()
    message: str = ""


@dataclass(frozen=True)
class _TimeIntervalRepair:
    missing: bool
    fixed: bool = False
    insertions: tuple[tuple[int, tuple[bytes, ...]], ...] = ()
    message: str = ""


def _is_header_record(line: bytes) -> bool:
    """Detect standard header labels in data, never inside a valid event."""
    return line[60:80].strip() in _HEADER_LABELS


def _is_statistics_event(records: list[tuple[int, int, bytes]]) -> bool:
    """Identify a *statistics-only* observation-count report, not a phase update.

    Some writers append the complete '# OF SATELLITES' + 'PRN / # OF OBS'
    report as a flag-4 block with blank timestamp (e.g. '> ... 4243').
    Although its framing resembles a header-update event, the requested
    repair removes this statistics report wherever it occurs. In particular,
    do *not* drop ordinary flag-4 updates such as SYS / PHASE SHIFT.
    """
    labels = {line[60:80].strip() for _, _, line in records}
    return (
        b"# OF SATELLITES" in labels
        and b"PRN / # OF OBS" in labels
        and labels <= {b"# OF SATELLITES", b"PRN / # OF OBS", b"COMMENT"}
    )


class _ObservationTypes:
    def __init__(self) -> None:
        self.counts: dict[bytes, int] = {}
        self._continued: bytes | None = None
        self._types: dict[bytes, list[bytes]] = {}

    def add(self, line: bytes) -> None:
        if line[60:80].strip() != b"SYS / # / OBS TYPES":
            return

        system = line[:1]
        if system.strip():
            if system not in b"GREJCIS" or not line[3:6].strip().isdigit():
                raise RinexRepairError("Invalid SYS / # / OBS TYPES header.")
            expected = int(line[3:6])
            if expected <= 0:
                raise RinexRepairError("No observation types declared for a GNSS.")
            self.counts[system] = expected
            self._types[system] = []
            self._continued = system
        else:
            system = self._continued
            if system is None:
                raise RinexRepairError("Orphan observation-type continuation record.")

        obs = line[6:60].split()
        self._types[system].extend(obs)
        if len(self._types[system]) > self.counts[system]:
            raise RinexRepairError("Too many observation types declared in header.")
        if len(self._types[system]) == self.counts[system]:
            self._continued = None

    def require_complete(self) -> None:
        if not self.counts or self._continued is not None:
            raise RinexRepairError("Missing or incomplete SYS / # / OBS TYPES records.")
        for system, expected in self.counts.items():
            if len(self._types[system]) != expected:
                raise RinexRepairError("Incomplete observation types for " + system.decode("ascii"))

    def observation_codes(self, system: bytes) -> list[bytes]:
        return self._types[system]


def _epoch_date(header: bytes) -> datetime:
    """Read an ordinary epoch's calendar date, retaining subsecond precision."""
    fields = header[2:29].split()
    year, month, day, hour, minute = (int(item) for item in fields[:5])
    second = float(fields[5])
    whole = min(int(second), 59)  # datetime cannot represent leap second 60.
    decimal = fields[5].partition(b".")[2]
    micros = int(decimal[:6].ljust(6, b"0")) if decimal else 0
    return datetime(year, month, day, hour, minute, whole, micros)


def _range_for_satellite(
    sat: bytes, date: datetime | None,
    atx_index: dict[str, list[DateRange]] | None,
) -> tuple[tuple[float, float], tuple[float, float]] | None:
    block = None
    if (
        sat.startswith(b"C") and sat not in _OUT_OF_RANGE_EXEMPT_SATS
        and date is not None and atx_index is not None
    ):
        block = atxProcessor.GetCorrespondingBlock(atx_index, date, sat.decode("ascii"))
    return observation_bounds(sat, block)


def _blank_out_of_range_fields(
    line: bytes, codes: list[bytes], limits: tuple[tuple[float, float], tuple[float, float]],
) -> tuple[bytes, bool]:
    """Blank only offending 16-character slots; retain other bytes verbatim.

    Pseudorange (C), carrier phase (L) and Doppler (D) slots are checked;
    Doppler uses DOPPLER_RANGE (inclusive) on every frequency band.
    Structural validation must run before this function, so all nonempty
    numeric fields have already been checked for valid RINEX representation.
    """
    raw = line.rstrip(b"\r\n")
    newline = line[len(raw):]
    modified: bytearray | None = None
    for index, observation_code in enumerate(codes):
        if not observation_code:
            continue
        kind = observation_code[:1]
        if kind not in (b"C", b"L", b"D"):
            continue
        start = 3 + index * 16
        if start >= len(raw):
            break  # An omitted trailing empty field is already empty.
        value = raw[start : start + 14].strip()
        if not value:
            continue
        numeric = float(value.replace(b"D", b"E").replace(b"d", b"e"))
        # In RINEX observation records, an explicitly written numeric zero
        # is treated like unavailable data for this plausibility check.
        # Preserve 0, 0.0, 0.000, -0.000, 0E+00, etc. exactly as written.
        if numeric == 0.0:
            continue
        # Preserve negative carrier phases on every band, regardless of magnitude.
        if kind == b"L":
            within_bounds = phase_within_bounds(numeric, limits[1])
        elif kind == b"D":
            low, high = _DOPPLER_RANGE
            within_bounds = low <= numeric <= high
        else:
            low, high = limits[0]
            within_bounds = low <= numeric <= high
        if not within_bounds:
            if modified is None:
                modified = bytearray(raw)
            end = min(start + 16, len(raw))
            modified[start:end] = b" " * (end - start)
    return (bytes(modified) + newline, True) if modified is not None else (line, False)


def _cancel_if_requested(cancel: Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise RinexRepairCancelled()


def read_antex_prns(source_path: str | Path) -> frozenset[bytes]:
    """Read every satellite PRN once, including systems absent from the range cache."""
    prns: set[bytes] = set()
    with Path(source_path).open("rb") as source:
        for line in source:
            if line[60:80].strip() != b"TYPE / SERIAL NO":
                continue
            prn = line[20:40].strip().upper()
            if _SATELLITE_ID.fullmatch(prn) and prn[1:3] != b"00":
                prns.add(prn)
    if not prns:
        raise RinexRepairError("No satellite PRNs were found in the selected ANTEX file.")
    return frozenset(prns)


def _read_header(source: BinaryIO) -> _HeaderInfo:
    first = source.readline()
    # Match Epoch Availability's utf-8-sig header handling without
    # changing the original bytes in the output copy.
    plain_first = first[3:] if first.startswith(b"\xef\xbb\xbf") else first
    try:
        version = float(plain_first[:9].strip())
    except ValueError as exc:
        raise RinexRepairError("Missing RINEX version header.") from exc
    if (
        not 3.0 <= version < 5.0
        or plain_first[20:21] != b"O"
        or plain_first[60:80].strip() != b"RINEX VERSION / TYPE"
    ):
        raise RinexRepairError("RINEX repair supports plain RINEX 3.xx/4.xx observation files.")

    types = _ObservationTypes()
    rinex_system = plain_first[40:41]
    approx_position_present = False
    glonass_frequency_present = False
    glonass_frequency_records: list[tuple[int, bytes]] = []
    after_antenna_type_offset: int | None = None
    first_antenna_record_offset: int | None = None
    after_observation_types_offset: int | None = None

    interval_present = False
    interval_offset: int | None = None
    interval_after_offset: int | None = None
    time_first_present = False
    time_first_offset: int | None = None
    time_first_after_offset: int | None = None
    time_first_system: bytes | None = None
    time_last_present = False
    time_last_offset: int | None = None
    time_last_after_offset: int | None = None
    time_last_system: bytes | None = None

    for line_number in range(2, 200_002):
        offset = source.tell()
        line = source.readline()
        if not line:
            raise RinexRepairError("END OF HEADER is missing.")
        after_offset = source.tell()
        label = line[60:80].strip()
        if label == b"APPROX POSITION XYZ":
            approx_position_present = True
        elif label == b"GLONASS SLOT / FRQ #":
            glonass_frequency_present = True
            glonass_frequency_records.append((offset, line))
        elif label == b"SYS / # / OBS TYPES":
            after_observation_types_offset = after_offset
        elif label == b"ANT # / TYPE":
            after_antenna_type_offset = after_offset
        elif label.startswith(b"ANTENNA:") and first_antenna_record_offset is None:
            first_antenna_record_offset = offset
        elif label == b"INTERVAL":
            interval_present = True
            if interval_offset is None:
                interval_offset = offset
                interval_after_offset = after_offset
        elif label == b"TIME OF FIRST OBS":
            time_first_present = True
            if time_first_offset is None:
                time_first_offset = offset
                time_first_after_offset = after_offset
                raw = line.rstrip(b"\r\n")
                time_first_system = raw[48:51] if len(raw) >= 51 else b""
        elif label == b"TIME OF LAST OBS":
            time_last_present = True
            if time_last_offset is None:
                time_last_offset = offset
                time_last_after_offset = after_offset
                raw = line.rstrip(b"\r\n")
                time_last_system = raw[48:51] if len(raw) >= 51 else b""
        if label == b"END OF HEADER":
            types.require_complete()
            raw = line.rstrip(b"\r\n")
            newline = line[len(raw):] or b"\n"
            insertion_offset = (
                after_antenna_type_offset
                if after_antenna_type_offset is not None
                else first_antenna_record_offset
                if first_antenna_record_offset is not None
                else offset
            )
            return _HeaderInfo(
                types=types,
                end_line_number=line_number,
                end_header_offset=offset,
                rinex_system=rinex_system,
                approx_position_present=approx_position_present,
                approx_insertion_offset=insertion_offset,
                glonass_frequency_present=glonass_frequency_present,
                glonass_frequency_insertion_offset=(
                    glonass_frequency_records[0][0]
                    if glonass_frequency_records
                    else after_observation_types_offset
                    if after_observation_types_offset is not None
                    else offset
                ),
                glonass_frequency_records=tuple(glonass_frequency_records),
                interval_present=interval_present,
                interval_offset=interval_offset,
                interval_after_offset=interval_after_offset,
                time_first_present=time_first_present,
                time_first_offset=time_first_offset,
                time_first_after_offset=time_first_after_offset,
                time_first_system=time_first_system,
                time_last_present=time_last_present,
                time_last_offset=time_last_offset,
                time_last_after_offset=time_last_after_offset,
                time_last_system=time_last_system,
                newline=newline,
            )
        types.add(line)
    raise RinexRepairError("RINEX header is unexpectedly long.")


def _time_system_for_missing_header(header: _HeaderInfo) -> bytes:
    """Use GPS for every TIME OF FIRST/LAST OBS record created by repair.

    Existing TIME OF FIRST OBS / TIME OF LAST OBS records are preserved
    byte-for-byte. This project-specific rule applies only when a missing
    record has to be created, regardless of whether the observation file is
    mixed-GNSS or contains a single GNSS constellation.
    """
    return b"GPS"


def _format_interval_line(interval: float, newline: bytes) -> bytes:
    payload = f"{interval:10.3f}".encode("ascii").ljust(60, b" ")
    return payload + b"INTERVAL" + newline


def _format_time_of_obs_line(
    epoch_header: bytes, time_system: bytes, label: bytes, newline: bytes,
) -> bytes:
    fields = epoch_header[2:29].split()
    if len(fields) != 6:
        raise RinexRepairError("Unable to read observation epoch time for header repair.")
    try:
        year, month, day, hour, minute = (int(item) for item in fields[:5])
        second = float(fields[5])
    except (ValueError, OverflowError) as exc:
        raise RinexRepairError("Unable to read observation epoch time for header repair.") from exc

    body = (
        f"{year:6d}{month:6d}{day:6d}{hour:6d}{minute:6d}{second:13.7f}"
    ).encode("ascii")
    body += b" " * 5 + time_system[:3].ljust(3, b" ") + b" " * 9
    if len(body) != 60:
        raise RinexRepairError("Unable to format observation time header record.")
    return body + label + newline


def _compute_time_interval_header(
    header: _HeaderInfo,
    first_epoch_header: bytes | None,
    first_epoch_dates: list[datetime],
    last_epoch_header: bytes | None,
) -> _TimeIntervalRepair:
    """Create only the missing INTERVAL/FIRST/LAST header records.

    INTERVAL is the minimum positive spacing among the first ten ordinary
    observation epochs. TIME OF FIRST/LAST OBS come from the first/last
    ordinary observation epoch. Existing records are retained byte-for-byte.
    """
    missing_interval = not header.interval_present
    missing_first = not header.time_first_present
    missing_last = not header.time_last_present
    missing = missing_interval or missing_first or missing_last
    if not missing:
        return _TimeIntervalRepair(missing=False)

    interval_line: bytes | None = None
    first_line: bytes | None = None
    last_line: bytes | None = None

    if missing_interval:
        spacings = [
            (second - first).total_seconds()
            for first, second in zip(first_epoch_dates, first_epoch_dates[1:])
            if (second - first).total_seconds() > 0.0
        ]
        if not spacings:
            return _TimeIntervalRepair(
                missing=True,
                message=(
                    "INTERVAL is missing, but fewer than two usable ordinary "
                    "observation epochs are available."
                ),
            )
        interval_line = _format_interval_line(min(spacings), header.newline)

    time_system: bytes | None = None
    if missing_first or missing_last:
        time_system = _time_system_for_missing_header(header)
        if time_system is None:
            return _TimeIntervalRepair(
                missing=True,
                message=(
                    "TIME OF FIRST/LAST OBS is missing in a mixed RINEX file, "
                    "and its time-system identifier cannot be inferred safely."
                ),
            )

    if missing_first:
        if first_epoch_header is None:
            return _TimeIntervalRepair(
                missing=True,
                message="TIME OF FIRST OBS is missing, but no ordinary observation epoch was found.",
            )
        assert time_system is not None
        first_line = _format_time_of_obs_line(
            first_epoch_header, time_system, b"TIME OF FIRST OBS", header.newline,
        )

    if missing_last:
        if last_epoch_header is None:
            return _TimeIntervalRepair(
                missing=True,
                message="TIME OF LAST OBS is missing, but no ordinary observation epoch was found.",
            )
        assert time_system is not None
        last_line = _format_time_of_obs_line(
            last_epoch_header, time_system, b"TIME OF LAST OBS", header.newline,
        )

    insertions: dict[int, list[bytes]] = {}

    def append_at(offset: int, line: bytes) -> None:
        insertions.setdefault(offset, []).append(line)

    interval_insert_offset: int | None = None
    if interval_line is not None:
        interval_insert_offset = (
            header.time_first_offset
            if header.time_first_offset is not None
            else header.time_last_offset
            if header.time_last_offset is not None
            else header.end_header_offset
        )
        append_at(interval_insert_offset, interval_line)

    first_insert_offset: int | None = None
    if first_line is not None:
        if interval_line is not None:
            # Append after the just-created INTERVAL at the same insertion
            # point when the original header has no INTERVAL.
            assert interval_insert_offset is not None
            first_insert_offset = interval_insert_offset
        elif header.interval_after_offset is not None:
            first_insert_offset = header.interval_after_offset
        elif header.time_last_offset is not None:
            first_insert_offset = header.time_last_offset
        else:
            first_insert_offset = header.end_header_offset
        append_at(first_insert_offset, first_line)

    if last_line is not None:
        if first_line is not None:
            assert first_insert_offset is not None
            last_insert_offset = first_insert_offset
        elif header.time_first_after_offset is not None:
            last_insert_offset = header.time_first_after_offset
        elif header.interval_after_offset is not None:
            last_insert_offset = header.interval_after_offset
        else:
            last_insert_offset = header.end_header_offset
        append_at(last_insert_offset, last_line)

    ordered = tuple(
        (offset, tuple(lines))
        for offset, lines in sorted(insertions.items(), key=lambda item: item[0])
    )
    return _TimeIntervalRepair(
        missing=True,
        fixed=True,
        insertions=ordered,
    )


def needs_approx_position_navigation(source_path: str | Path) -> bool:
    """Return whether Header Case 1 can use broadcast navigation.

    Only the header and first ordinary observation epoch are inspected. This
    avoids a navigation download when APPROX POSITION XYZ already exists or
    when fewer than four usable first-epoch GPS pseudoranges are available.
    """
    path = Path(source_path)
    if path.suffix.lower() == ".crx" or re.fullmatch(r"\.\d{2}d", path.suffix, re.I):
        return False
    with path.open("rb", buffering=1024 * 1024) as source:
        header = _read_header(source)
        if header.approx_position_present:
            return False

        first_epoch_started = False
        gps_satellites: set[bytes] = set()
        special_left = 0
        while True:
            line = source.readline()
            if not line:
                return False
            if special_left:
                special_left -= 1
                continue
            parsed = _parse_epoch(line) if line.startswith(b">") else None
            if parsed is not None:
                flag, count = parsed
                if first_epoch_started:
                    return len(gps_satellites) >= 4
                if flag in (0, 1):
                    first_epoch_started = True
                else:
                    special_left = count
                continue
            if not first_epoch_started:
                continue
            valid, sat = _valid_observation(line, header.types)
            if not valid or sat[:1] != b"G" or sat in gps_satellites:
                continue
            pseudorange = _extract_gps_pseudorange(
                line, header.types.observation_codes(b"G"),
            )
            if pseudorange is not None:
                gps_satellites.add(sat)
                if len(gps_satellites) >= 4:
                    return True


def needs_glonass_frequency_navigation(source_path: str | Path) -> bool:
    """Return whether GLONASS SLOT / FRQ # records need BRDC verification.

    Every plain RINEX file declaring GLONASS observations is checked against
    the corresponding daily broadcast file. This permits both completely
    missing and partially populated GLONASS SLOT / FRQ # blocks to be fixed.
    """
    path = Path(source_path)
    if path.suffix.lower() == ".crx" or re.fullmatch(r"\.\d{2}d", path.suffix, re.I):
        return False
    with path.open("rb", buffering=1024 * 1024) as source:
        header = _read_header(source)
    return b"R" in header.types.counts


def _parse_glonass_frequency_records(
    records: tuple[tuple[int, bytes], ...],
) -> dict[str, int]:
    """Read PRN/frequency pairs from existing Table A2 header records."""
    assignments: dict[str, int] = {}
    pattern = re.compile(rb"(R[0-9]{2})\s+([+-]?\d{1,2})(?=\s|$)")
    for _, line in records:
        for match in pattern.finditer(line[:60]):
            prn = match.group(1).decode("ascii")
            try:
                frequency = int(match.group(2))
            except ValueError:
                continue
            assignments[prn] = frequency
    return assignments


def _format_glonass_frequency_lines(
    assignments: list[tuple[str, int]], newline: bytes,
) -> tuple[bytes, ...]:
    """Format Table A2 GLONASS SLOT / FRQ # records (max. 8 per line)."""
    lines: list[bytes] = []
    total = len(assignments)
    for start in range(0, total, 8):
        chunk = assignments[start : start + 8]
        prefix = f"{total:3d} " if start == 0 else "    "
        payload = prefix + "".join(
            f"{prn} {frequency:2d} " for prn, frequency in chunk
        )
        text = (payload.ljust(60) + "GLONASS SLOT / FRQ #").ljust(80)
        lines.append(text.encode("ascii") + newline)
    return tuple(lines)


def _compute_glonass_frequency_header(
    source_path: Path, epoch_date: datetime, newline: bytes,
    existing_assignments: dict[str, int] | None = None,
) -> tuple[tuple[bytes, ...], bool, str]:
    """Verify/complete GLONASS slot/frequency header lines from daily BRDC.

    RINEX 3.05 Table A2 restricts observation-header GLONASS frequency
    numbers to -7...+6. Broadcast navigation may contain newer values up to
    +13; values outside the Table A2 range are not inserted. For each
    representable slot, the broadcast record nearest the first ordinary
    observation epoch is used. Existing header assignments are preserved;
    only PRNs missing from the header are added.

    Returns ``(replacement_lines, issue_detected, message)``. Replacement
    lines are empty when the existing header is already complete.
    """
    existing = dict(existing_assignments or {})
    nav_folder = source_path.parent / "navdata"
    nav_file = OrbFileMapper(str(nav_folder)).GetFileForDate(epoch_date)
    if not nav_file or not Path(nav_file).is_file():
        return (), not bool(existing), (
            "Broadcast navigation data are unavailable for "
            + epoch_date.strftime("%Y-%m-%d")
            + "."
        )
    try:
        ephemerides = RinexNavParser.LoadGlonassEphemerides(nav_file)
    except (OSError, ValueError, IndexError) as exc:
        return (), not bool(existing), f"Unable to read GLONASS broadcast navigation data: {exc}"

    by_prn: dict[str, list] = {}
    for eph in ephemerides:
        frequency = eph.FrequencyNumber
        if not eph.PRN.startswith("R") or frequency is None:
            continue
        if not -7 <= frequency <= 6:
            continue
        by_prn.setdefault(eph.PRN, []).append(eph)

    broadcast: dict[str, int] = {}
    for prn in sorted(by_prn, key=lambda value: int(value[1:])):
        candidates = by_prn[prn]
        closest = min(
            candidates,
            key=lambda eph: abs((eph.Epoch - epoch_date).total_seconds()),
        )
        broadcast[prn] = int(closest.FrequencyNumber)

    if not broadcast:
        return (), not bool(existing), (
            "No representable GLONASS FDMA frequency numbers were found in broadcast navigation."
        )

    missing_prns = [prn for prn in broadcast if prn not in existing]
    if not missing_prns:
        return (), False, ""

    combined = dict(existing)
    for prn in missing_prns:
        combined[prn] = broadcast[prn]
    assignments = sorted(combined.items(), key=lambda item: int(item[0][1:]))
    return _format_glonass_frequency_lines(assignments, newline), True, ""


def _extract_gps_pseudorange(line: bytes, codes: list[bytes]) -> float | None:
    """Use a usable GPS code measurement, preferring an L1 code if present."""
    raw = line.rstrip(b"\r\n")
    preferred = [
        index for index, code in enumerate(codes)
        if code.startswith(b"C1")
    ]
    preferred.extend(
        index for index, code in enumerate(codes)
        if code.startswith(b"C") and not code.startswith(b"C1")
    )
    low, high = _OBSERVATION_RANGES[b"G"][0]
    for index in preferred:
        start = 3 + index * 16
        if start >= len(raw):
            continue
        value = raw[start : start + 14].strip()
        if not value:
            continue
        try:
            numeric = float(value.replace(b"D", b"E").replace(b"d", b"e"))
        except (ValueError, OverflowError):
            continue
        if numeric == 0.0 or not math.isfinite(numeric):
            continue
        if low <= numeric <= high:
            return numeric
    return None


def _wrap_gps_week_seconds(seconds: float) -> float:
    half_week = 302_400.0
    week = 604_800.0
    while seconds > half_week:
        seconds -= week
    while seconds < -half_week:
        seconds += week
    return seconds


def _select_gps_ephemeris(candidates: list, when: datetime):
    sow = _gps_seconds_of_week_precise(when)
    best = None
    best_age = None
    for eph in candidates:
        if eph.PRN[:1] != "G" or eph.SqrtA <= 0.0 or int(round(eph.SVHealth)) != 0:
            continue
        age = abs(_wrap_gps_week_seconds(sow - eph.Toe))
        if age > _GPS_MAX_TOE_AGE:
            continue
        if best_age is None or age < best_age:
            best = eph
            best_age = age
    return best


def _gps_seconds_of_week_precise(when: datetime) -> float:
    """GPS seconds-of-week without the 0.5 s rounding used by visibility."""
    gps_epoch = datetime(1980, 1, 6)
    return (when - gps_epoch).total_seconds() % 604_800.0


def _gps_ecef_m(eph, satellite_time: datetime) -> tuple[float, float, float] | None:
    """Propagate a GPS broadcast ephemeris at GPST, following RTKLIB eph2pos()."""
    a = eph.SqrtA * eph.SqrtA
    if a <= 0.0:
        return None

    tk = _wrap_gps_week_seconds(
        _gps_seconds_of_week_precise(satellite_time) - eph.Toe
    )
    mean_motion = math.sqrt(_MU_GPS / (a * a * a)) + eph.DeltaN
    mean_anomaly = eph.M0 + mean_motion * tk
    eccentric_anomaly = mean_anomaly
    converged = False
    for _ in range(30):
        previous = eccentric_anomaly
        denominator = 1.0 - eph.Eccentricity * math.cos(previous)
        if abs(denominator) < 1.0e-15:
            return None
        eccentric_anomaly -= (
            eccentric_anomaly
            - eph.Eccentricity * math.sin(eccentric_anomaly)
            - mean_anomaly
        ) / denominator
        if abs(eccentric_anomaly - previous) <= 1.0e-14:
            converged = True
            break
    if not converged:
        return None

    sin_e = math.sin(eccentric_anomaly)
    cos_e = math.cos(eccentric_anomaly)
    argument = math.atan2(
        math.sqrt(max(0.0, 1.0 - eph.Eccentricity * eph.Eccentricity)) * sin_e,
        cos_e - eph.Eccentricity,
    ) + eph.Omega
    radius = a * (1.0 - eph.Eccentricity * cos_e)
    inclination = eph.I0 + eph.IDot * tk
    sin_2u = math.sin(2.0 * argument)
    cos_2u = math.cos(2.0 * argument)
    argument += eph.Cus * sin_2u + eph.Cuc * cos_2u
    radius += eph.Crs * sin_2u + eph.Crc * cos_2u
    inclination += eph.Cis * sin_2u + eph.Cic * cos_2u

    orbital_x = radius * math.cos(argument)
    orbital_y = radius * math.sin(argument)
    ascending_node = (
        eph.Omega0
        + (eph.OmegaDot - _OMGE) * tk
        - _OMGE * eph.Toe
    )
    sin_node = math.sin(ascending_node)
    cos_node = math.cos(ascending_node)
    cos_i = math.cos(inclination)
    xyz = (
        orbital_x * cos_node - orbital_y * cos_i * sin_node,
        orbital_x * sin_node + orbital_y * cos_i * cos_node,
        orbital_y * math.sin(inclination),
    )
    if not all(math.isfinite(value) for value in xyz):
        return None
    return xyz


def _gps_clock_at_satellite_time(eph, satellite_time: datetime) -> float:
    """RTKLIB-style GPS broadcast clock including relativity, excluding TGD."""
    toc_seconds = (satellite_time - eph.Epoch).total_seconds()
    polynomial = (
        eph.ClockBias
        + eph.ClockDrift * toc_seconds
        + eph.ClockDriftRate * toc_seconds * toc_seconds
    )
    a = eph.SqrtA * eph.SqrtA
    if a <= 0.0:
        return polynomial
    tk = _wrap_gps_week_seconds(
        _gps_seconds_of_week_precise(satellite_time) - eph.Toe
    )
    mean_motion = math.sqrt(_MU_GPS / (a * a * a)) + eph.DeltaN
    mean_anomaly = eph.M0 + mean_motion * tk
    eccentric_anomaly = mean_anomaly
    for _ in range(30):
        previous = eccentric_anomaly
        denominator = 1.0 - eph.Eccentricity * math.cos(previous)
        if abs(denominator) < 1.0e-15:
            break
        eccentric_anomaly -= (
            eccentric_anomaly
            - eph.Eccentricity * math.sin(eccentric_anomaly)
            - mean_anomaly
        ) / denominator
        if abs(eccentric_anomaly - previous) <= 1.0e-14:
            break
    relativity = (
        -2.0
        * math.sqrt(_MU_GPS * a)
        * eph.Eccentricity
        * math.sin(eccentric_anomaly)
        / (_CLIGHT * _CLIGHT)
    )
    return polynomial + relativity


def _gps_transmission_state(
    receive_time: datetime,
    pseudorange: float,
    candidates: list,
) -> tuple[tuple[float, float, float], float] | None:
    """Compute GPS satellite position/clock at signal transmission time."""
    transmission_time = receive_time - timedelta(seconds=pseudorange / _CLIGHT)
    eph = _select_gps_ephemeris(candidates, transmission_time)
    if eph is None:
        return None

    # RTKLIB eph2clk() iteratively removes the satellite clock error from the
    # pseudorange-derived transmission time before propagating the orbit.
    clock_argument = (transmission_time - eph.Epoch).total_seconds()
    for _ in range(2):
        clock_argument -= (
            eph.ClockBias
            + eph.ClockDrift * clock_argument
            + eph.ClockDriftRate * clock_argument * clock_argument
        )
    initial_clock = (
        eph.ClockBias
        + eph.ClockDrift * clock_argument
        + eph.ClockDriftRate * clock_argument * clock_argument
    )
    transmission_time -= timedelta(seconds=initial_clock)

    satellite_xyz = _gps_ecef_m(eph, transmission_time)
    if satellite_xyz is None:
        return None
    if math.sqrt(sum(value * value for value in satellite_xyz)) < 6_378_137.0:
        return None
    clock_bias = _gps_clock_at_satellite_time(eph, transmission_time)
    if not math.isfinite(clock_bias):
        return None
    return satellite_xyz, clock_bias


def _solve_4x4(matrix: list[list[float]], rhs: list[float]) -> list[float] | None:
    augmented = [matrix[row][:] + [rhs[row]] for row in range(4)]
    for column in range(4):
        pivot = max(range(column, 4), key=lambda row: abs(augmented[row][column]))
        if abs(augmented[pivot][column]) < 1.0e-12:
            return None
        if pivot != column:
            augmented[column], augmented[pivot] = augmented[pivot], augmented[column]
        divisor = augmented[column][column]
        for item in range(column, 5):
            augmented[column][item] /= divisor
        for row in range(4):
            if row == column:
                continue
            factor = augmented[row][column]
            if factor == 0.0:
                continue
            for item in range(column, 5):
                augmented[row][item] -= factor * augmented[column][item]
    return [augmented[row][4] for row in range(4)]


def _least_squares_position(
    satellite_data: list[tuple[float, tuple[float, float, float], float]],
) -> tuple[float, float, float] | None:
    """Four-unknown GPS SPP: X, Y, Z and receiver clock bias in metres."""
    if len(satellite_data) < 4:
        return None
    state = [0.0, 0.0, 0.0, 0.0]
    for _ in range(_SPP_MAX_ITERATIONS):
        normal = [[0.0] * 4 for _ in range(4)]
        right = [0.0] * 4
        used = 0
        for pseudorange, satellite_xyz, satellite_clock in satellite_data:
            dx = satellite_xyz[0] - state[0]
            dy = satellite_xyz[1] - state[1]
            dz = satellite_xyz[2] - state[2]
            geometric = math.sqrt(dx * dx + dy * dy + dz * dz)
            if geometric <= 0.0:
                continue
            unit = (dx / geometric, dy / geometric, dz / geometric)
            sagnac = _OMGE * (
                satellite_xyz[0] * state[1] - satellite_xyz[1] * state[0]
            ) / _CLIGHT
            computed = geometric + sagnac + state[3] - _CLIGHT * satellite_clock
            residual = pseudorange - computed
            design = [-unit[0], -unit[1], -unit[2], 1.0]
            for row in range(4):
                right[row] += design[row] * residual
                for column in range(4):
                    normal[row][column] += design[row] * design[column]
            used += 1
        if used < 4:
            return None
        correction = _solve_4x4(normal, right)
        if correction is None or not all(math.isfinite(value) for value in correction):
            return None
        for index in range(4):
            state[index] += correction[index]
        if math.sqrt(sum(value * value for value in correction)) < _SPP_CONVERGENCE:
            position_norm = math.sqrt(sum(state[index] * state[index] for index in range(3)))
            if 1.0e6 < position_norm < 1.0e8 and all(
                math.isfinite(state[index]) for index in range(3)
            ):
                return state[0], state[1], state[2]
            return None
    return None


def _format_approx_position_line(
    xyz: tuple[float, float, float], newline: bytes,
) -> bytes:
    text = (
        f"{xyz[0]:14.4f}{xyz[1]:14.4f}{xyz[2]:14.4f}"
        .ljust(60)
        + "APPROX POSITION XYZ"
    ).ljust(80)
    return text.encode("ascii") + newline


def _compute_approx_position(
    source_path: Path,
    epoch_date: datetime,
    observations: list[tuple[str, float]],
) -> tuple[tuple[float, float, float] | None, str]:
    if len(observations) < 4:
        return None, (
            "Fewer than four usable GPS pseudorange observations are available "
            "in the first observation epoch."
        )
    nav_folder = source_path.parent / "navdata"
    nav_file = OrbFileMapper(str(nav_folder)).GetFileForDate(epoch_date)
    if not nav_file or not Path(nav_file).is_file():
        return None, (
            "Broadcast navigation data are unavailable for "
            + epoch_date.strftime("%Y-%m-%d")
            + "."
        )
    try:
        ephemerides = RinexNavParser.LoadEphemerides(nav_file)
    except (OSError, ValueError, IndexError) as exc:
        return None, f"Unable to read broadcast navigation data: {exc}"
    by_prn: dict[str, list] = {}
    for eph in ephemerides:
        if eph.PRN.startswith("G"):
            by_prn.setdefault(eph.PRN, []).append(eph)

    satellite_data: list[tuple[float, tuple[float, float, float], float]] = []
    for prn, pseudorange in observations:
        state = _gps_transmission_state(epoch_date, pseudorange, by_prn.get(prn, []))
        if state is None:
            continue
        satellite_xyz, satellite_clock = state
        satellite_data.append((pseudorange, satellite_xyz, satellite_clock))
    if len(satellite_data) < 4:
        return None, (
            "Fewer than four first-epoch GPS satellites have usable broadcast "
            "ephemerides and clocks."
        )
    xyz = _least_squares_position(satellite_data)
    if xyz is None:
        return None, "GPS pseudorange least-squares position did not converge."
    return xyz, ""


def _parse_epoch(line: bytes) -> tuple[int, int] | None:
    """Return (flag, record_count) for a structurally valid epoch header."""
    raw = line.rstrip(b"\r\n")
    if not raw.startswith(b">"):
        return None

    if len(raw) < 35:
        return None

    if raw[31:32] not in (b"0", b"1", b"2", b"3", b"4", b"5", b"6"):
        return None
    if not raw[32:35].strip().isdigit():
        return None
    flag, count = int(raw[31:32]), int(raw[32:35])
    fields = raw[2:29].split()
    if len(fields) == 0 and flag in (2, 3, 4, 5):
        return flag, count
    if len(fields) != 6:
        return None
    try:
        year, month, day, hour, minute = map(int, fields[:5])
        seconds = float(fields[5])
        if not (0 <= seconds < 61 and math.isfinite(seconds)):
            return None
        # datetime validates calendar components. RINEX can express leap
        # second 60; datetime cannot, so cap only for calendar validation.
        datetime(year, month, day, hour, minute, min(int(seconds), 59))
    except (ValueError, OverflowError):
        return None
    return flag, count


def _valid_observation(line: bytes, types: _ObservationTypes) -> tuple[bool, bytes]:
    raw = line.rstrip(b"\r\n")
    sat = raw[:3]
    # Accept a space-padded single-digit PRN in the existing three-column field.
    if len(sat) == 3 and sat[1:2] == b" " and b"0" <= sat[2:3] <= b"9":
        sat = sat[:1] + b"0" + sat[2:3]
    if len(sat) != 3 or not _SATELLITE_ID.fullmatch(sat) or sat[1:3] == b"00":
        return False, sat
    expected = types.counts.get(sat[:1])
    if expected is None:
        return False, sat

    data = raw[3:]
    if len(data.rstrip(b" \t")) > expected * 16:
        return False, sat
    if b"\x00" in raw or b"\t" in data:
        return False, sat

    # A trailing run of entirely absent fields is permissible: it conveys
    # blank measurements without inventing values. However every field that
    # is present must have a valid F14 observation, LLI and SSI layout.
    for n in range(expected):
        chunk = data[n * 16 : (n + 1) * 16]
        if not chunk:
            break
        value = chunk[:14].strip()
        if value:
            if not _NUMBER.fullmatch(value):
                return False, sat
            try:
                if not math.isfinite(float(value.replace(b"D", b"E").replace(b"d", b"e"))):
                    return False, sat
            except (ValueError, OverflowError):
                return False, sat
        # Short final field can legitimately omit empty LLI/SSI columns.
        if len(chunk) >= 15 and chunk[14:15] not in b" 0123456789":
            return False, sat
        if len(chunk) >= 16 and chunk[15:16] not in b" 0123456789":
            return False, sat
        if not value and chunk[14:16].strip():
            return False, sat
    return True, sat


def _epoch_key(header: bytes) -> tuple:
    fields = header[2:29].split()
    # Decimal preserves the seventh fractional-second digit and leap-second 60.
    return (*map(int, fields[:5]), Decimal(fields[5].decode("ascii")))


def _observation_signature(line: bytes, sat: bytes, types: _ObservationTypes) -> bytes:
    observations = []
    raw = line.rstrip(b"\r\n")
    for index, code in enumerate(types.observation_codes(sat[:1])):
        field = raw[3 + 16 * index:3 + 16 * (index + 1)].ljust(16)
        value = field[:14].strip()
        numeric = float(value.replace(b"D", b"E").replace(b"d", b"e")).hex() if value else ""
        observations.append(code + b":" + numeric.encode("ascii") + b":" + field[14:16])
    return hashlib.sha256(sat + b"|" + b"|".join(sorted(observations))).digest()


def _byte_progress(
    progress: Callable[[int], None] | None, total_bytes: int, first: int, last: int,
) -> Callable[[int], None] | None:
    """Map byte offsets onto first..last percent; report only when the value rises."""
    if progress is None:
        return None
    total = max(total_bytes, 1)
    reported = first - 1

    def report(offset: int) -> None:
        nonlocal reported
        percent = first + min(offset, total) * (last - first) // total
        if percent > reported:
            reported = percent
            progress(percent)

    return report


def _scan(
    source: BinaryIO, source_path: Path, cancel: Event | None,
    atx_index: dict[str, list[DateRange]] | None,
    atx_prns: frozenset[bytes] | None = None,
    report: Callable[[int], None] | None = None,
) -> tuple[
    dict[int, RepairedEpoch], set[int], list[_UnexpectedBlock],
    dict[int, bytes], list[tuple[str, tuple[str, ...]]], _ApproxPositionRepair,
    _GlonassFrequencyRepair, _TimeIntervalRepair, list[_DuplicateEpoch],
    dict[int, _UndefinedAntexRecord],
]:
    header = _read_header(source)
    types = header.types
    line_number = header.end_line_number
    repairs: dict[int, RepairedEpoch] = {}
    invalid_lines: set[int] = set()
    unexpected: list[_UnexpectedBlock] = []
    corrected_values: dict[int, bytes] = {}
    range_epochs: dict[int, tuple[str, tuple[str, ...]]] = {}
    kept_epochs: dict[tuple, _EpochCandidate] = {}
    duplicates: list[_DuplicateEpoch] = []
    # Membership in the selected ANTEX, independently of validity dates.
    # Build once; each observation needs only a constant-time byte-set lookup.
    if atx_prns is None and atx_index:
        atx_prns = frozenset(prn.upper().encode("ascii") for prn in atx_index)
    undefined_antex: dict[int, _UndefinedAntexRecord] = {}
    open_block: _UnexpectedBlock | None = None
    epoch: _Epoch | None = None
    last_epoch: str | None = None
    event_flag = -1
    special_left = 0
    event_header: tuple[int, int, bytes] | None = None
    event_records: list[tuple[int, int, bytes]] = []
    approx_repair = _ApproxPositionRepair(
        missing=not header.approx_position_present,
        insertion_offset=header.approx_insertion_offset,
    )
    glonass_repair = _GlonassFrequencyRepair(
        missing=(
            b"R" in header.types.counts
            and not header.glonass_frequency_present
        ),
        insertion_offset=header.glonass_frequency_insertion_offset,
    )
    glonass_assignments = _parse_glonass_frequency_records(
        header.glonass_frequency_records
    )
    glonass_checked = b"R" not in header.types.counts
    first_ordinary_epoch_seen = False
    # A malformed '>' cannot safely claim any following satellite records.
    # Remove the entire unassociated block up to the next *valid* epoch.
    discard_until_epoch = False

    def epoch_label(header: bytes) -> str:
        return header.rstrip(b"\r\n")[2:35].decode("ascii", errors="replace").strip()

    def finish_block() -> None:
        nonlocal open_block
        if open_block is not None:
            unexpected.append(open_block)
            open_block = None

    def remove_unexpected(offset: int, has_metadata: bool = False) -> None:
        nonlocal open_block
        invalid_lines.add(offset)
        if open_block is None or open_block.last_line != line_number - 1:
            finish_block()
            open_block = _UnexpectedBlock(line_number, line_number, last_epoch)
        else:
            open_block.last_line = line_number
        open_block.has_header_metadata |= has_metadata

    def finish_approx_position(candidate: _EpochCandidate) -> None:
        nonlocal approx_repair
        if approx_repair.missing:
            if _epoch_date(candidate.header) is None or len(candidate.gps_pseudoranges) == 0:
                approx_repair = _ApproxPositionRepair(
                    missing=True,
                    fixed=False,
                    insertion_offset=header.approx_insertion_offset,
                    message=(
                        "No usable GPS pseudorange observations are available "
                        "in the first observation epoch."
                    ),
                )
            else:
                xyz, message = _compute_approx_position(
                    source_path,
                    _epoch_date(candidate.header),
                    candidate.gps_pseudoranges,
                )
                if xyz is not None:
                    approx_repair = _ApproxPositionRepair(
                        missing=True,
                        fixed=True,
                        insertion_offset=header.approx_insertion_offset,
                        line=_format_approx_position_line(xyz, header.newline),
                    )
                else:
                    approx_repair = _ApproxPositionRepair(
                        missing=True,
                        fixed=False,
                        insertion_offset=header.approx_insertion_offset,
                        message=message,
                    )

    def finish_epoch() -> None:
        nonlocal epoch, last_epoch
        if epoch is None:
            return
        candidate = _EpochCandidate(
            epoch.offset, offset, epoch.header,
            not epoch.invalid_records
            and epoch.good_count + epoch.undefined_antex_count == epoch.declared,
            hashlib.sha256(b"".join(sorted(epoch.observation_signatures))).digest(),
            tuple(epoch.gps_pseudoranges),
        )
        key = _epoch_key(epoch.header)
        previous = kept_epochs.get(key)
        if previous is None:
            kept_epochs[key] = candidate
        else:
            identical = candidate.signature == previous.signature
            if candidate.valid != previous.valid:
                keep_new = candidate.valid
                reason = "retained the structurally valid epoch"
            elif identical:
                keep_new = False
                reason = "identical satellites and observations; retained first occurrence"
            else:
                keep_new = True
                reason = ("different valid epochs; retained last occurrence" if candidate.valid
                          else "both epochs need repair; retained last occurrence")
            removed, kept = (previous, candidate) if keep_new else (candidate, previous)
            duplicates.append(_DuplicateEpoch(removed, kept.offset, reason))
            if keep_new:
                kept_epochs[key] = candidate
        last_epoch = epoch_label(epoch.header)
        if epoch.out_of_range:
            range_epochs[epoch.offset] = (
                epoch.header[2:29].decode("ascii", errors="replace").strip(),
                tuple(satellite.decode("ascii") for satellite in epoch.out_of_range_satellites),
            )
        if epoch.broken or epoch.good_count != epoch.declared or epoch.undefined_antex_count:
            repairs[epoch.offset] = RepairedEpoch(
                epoch.offset,
                epoch.declared,
                epoch.good_count,
                last_epoch,
                structural=(
                    epoch.broken
                    or epoch.good_count + epoch.undefined_antex_count != epoch.declared
                ),
            )
        epoch = None

    while True:
        _cancel_if_requested(cancel)
        offset = source.tell()
        if report is not None:
            report(offset)
        line = source.readline()
        if not line:
            finish_epoch()
            finish_block()
            if special_left:
                raise RinexRepairError("Special-event records are incomplete.")
            retained = sorted(kept_epochs.values(), key=lambda item: item.offset)
            if retained:
                finish_approx_position(retained[0])
            time_repair = _compute_time_interval_header(
                header,
                retained[0].header if retained else None,
                [_epoch_date(item.header) for item in retained[:10]],
                retained[-1].header if retained else None,
            )
            removed_offsets = {item.removed.offset for item in duplicates}
            return (
                {key: value for key, value in repairs.items() if key not in removed_offsets},
                invalid_lines,
                unexpected,
                corrected_values,
                [value for key, value in range_epochs.items() if key not in removed_offsets],
                approx_repair,
                glonass_repair,
                time_repair,
                sorted(duplicates, key=lambda item: item.removed.offset),
                {key: value for key, value in undefined_antex.items()
                 if value.epoch_offset not in removed_offsets},
            )

        if special_left:
            # A special record may contain arbitrary COMMENT text, including
            # an initial >. Only a *valid* early epoch marks a broken event.
            if line.startswith(b">") and _parse_epoch(line) is not None:
                raise RinexRepairError("Special-event records are incomplete.")
            if event_flag == 4:
                event_records.append((offset, line_number, line))
            special_left -= 1
            if special_left == 0 and event_flag == 4:
                if _is_statistics_event(event_records):
                    assert event_header is not None
                    invalid_lines.add(event_header[0])
                    for discarded_offset, _, _ in event_records:
                        invalid_lines.add(discarded_offset)
                    unexpected.append(
                        _UnexpectedBlock(
                            event_header[1], line_number, last_epoch,
                            has_header_metadata=True,
                        )
                    )
                else:
                    # Apply real flag-4 header updates only after confirming
                    # this is not a trailing/embedded statistics report.
                    for _, _, record in event_records:
                        types.add(record)
                    types.require_complete()
                event_records = []
                event_header = None
            continue

        if discard_until_epoch:
            parsed = _parse_epoch(line) if line.startswith(b">") else None
            if parsed is None:
                remove_unexpected(offset, _is_header_record(line))
                continue
            finish_block()
            discard_until_epoch = False
            # Handle the new valid epoch below, without altering its bytes.
        elif line.startswith(b">"):
            parsed = _parse_epoch(line)
            if parsed is None:
                finish_epoch()
                remove_unexpected(offset)
                discard_until_epoch = True
                continue
            finish_block()
        else:
            parsed = None

        if parsed is not None:
            finish_epoch()
            flag, count = parsed
            if flag in (0, 1):
                # A later duplicate can replace the initial epoch. Keep GPS
                # candidates until the first retained epoch is known.
                collect_spp = approx_repair.missing
                ordinary_date = _epoch_date(line)
                if not glonass_checked and not first_ordinary_epoch_seen:
                    slot_lines, slot_issue, slot_message = _compute_glonass_frequency_header(
                        source_path, ordinary_date, header.newline, glonass_assignments,
                    )
                    glonass_checked = True
                    if slot_lines and slot_issue:
                        glonass_repair = _GlonassFrequencyRepair(
                            missing=True,
                            fixed=True,
                            insertion_offset=header.glonass_frequency_insertion_offset,
                            lines=slot_lines,
                            remove_offsets=frozenset(
                                record_offset
                                for record_offset, _ in header.glonass_frequency_records
                            ),
                        )
                    elif slot_issue:
                        glonass_repair = _GlonassFrequencyRepair(
                            missing=True,
                            fixed=False,
                            insertion_offset=header.glonass_frequency_insertion_offset,
                            message=slot_message,
                        )
                    else:
                        glonass_repair = _GlonassFrequencyRepair(
                            missing=False,
                            fixed=False,
                            insertion_offset=header.glonass_frequency_insertion_offset,
                            message=slot_message,
                        )
                epoch = _Epoch(
                    offset,
                    line,
                    count,
                    date=ordinary_date,
                    collect_spp=collect_spp,
                )
                first_ordinary_epoch_seen = True
            else:
                event_flag = flag
                special_left = count
                if flag == 4 and count:
                    event_header = (offset, line_number, line)
                    event_records = []
            continue

        if epoch is None:
            remove_unexpected(offset, _is_header_record(line))
            discard_until_epoch = True
            continue

        # Header-style statistics may be injected even between two satellite
        # records. Remove only those lines if the epoch still needs satellites;
        # otherwise, the block belongs to no epoch, so skip until the next
        # valid epoch marker. Flag-4 event payloads never reach this branch.
        if _is_header_record(line):
            epoch.invalid_records = True
            if epoch.good_count + epoch.undefined_antex_count >= epoch.declared:
                finish_epoch()
                discard_until_epoch = True
            remove_unexpected(offset, True)
            continue

        valid, sat = _valid_observation(line, types)
        if (
            atx_prns is not None and sat not in atx_prns and not sat.startswith((b"S", b"I"))
            and _SATELLITE_ID.fullmatch(sat) and sat[1:3] != b"00"
        ):
            finish_block()
            undefined_antex[offset] = _UndefinedAntexRecord(epoch.offset, epoch.header, sat)
            epoch.undefined_antex_count += 1
            # Keep duplicate-epoch comparison based on the original records.
            if valid and sat not in epoch.satellites:
                epoch.satellites.add(sat)
                epoch.observation_signatures.append(_observation_signature(line, sat, types))
            else:
                epoch.invalid_records = True
                epoch.broken = True
                epoch.observation_signatures.append(hashlib.sha256(line).digest())
            continue
        if valid and sat not in epoch.satellites:
            if line[:3] != sat:
                line = sat + line[3:]
                corrected_values[offset] = line
                epoch.broken = True
            finish_block()
            epoch.good_count += 1
            epoch.satellites.add(sat)
            epoch.observation_signatures.append(_observation_signature(line, sat, types))
            if (
                sat[:1] == b"C"
                and sat not in _OUT_OF_RANGE_EXEMPT_SATS
                and atx_index is None
            ):
                raise RinexRepairError(
                    "Select an ANTEX .atx file before repairing RINEX files "
                    "containing BeiDou observations (BDS-3 MEO identification)."
                )
            limits = _range_for_satellite(sat, epoch.date, atx_index)
            if epoch.collect_spp and sat[:1] == b"G":
                pseudorange = _extract_gps_pseudorange(
                    line,
                    types.observation_codes(b"G"),
                )
                if pseudorange is not None:
                    epoch.gps_pseudoranges.append((sat.decode("ascii"), pseudorange))
            if limits is not None:
                new_line, changed = _blank_out_of_range_fields(
                    line, types.observation_codes(sat[:1]), limits,
                )
                if changed:
                    corrected_values[offset] = new_line
                    epoch.out_of_range = True
                    if sat not in epoch.out_of_range_satellites:
                        epoch.out_of_range_satellites.append(sat)
        else:
            epoch.invalid_records = True
            epoch.observation_signatures.append(hashlib.sha256(line).digest())
            # Continue an injected metadata block until observations resume.
            if open_block is not None and open_block.has_header_metadata:
                remove_unexpected(offset)
            elif (
                epoch.good_count + epoch.undefined_antex_count >= epoch.declared
                and not _SATELLITE_ID.fullmatch(sat)
            ):
                finish_epoch()
                discard_until_epoch = True
                remove_unexpected(offset)
            else:
                finish_block()
                epoch.broken = True
                invalid_lines.add(offset)


def _reserve_names(source_path: Path) -> tuple[Path, Path]:
    """Do not overwrite the input, an earlier fixed file, or an earlier log."""
    n = 1
    while True:
        suffix = "" if n == 1 else f"_{n}"
        fixed = source_path.with_name(f"{source_path.stem}_fixed{suffix}{source_path.suffix}")
        log = source_path.with_name(f"{source_path.stem}_error_log{suffix}.txt")
        if not fixed.exists() and not log.exists() and fixed != source_path:
            return fixed, log
        n += 1


def repair_broken_observations(
    source_path: str | Path,
    cancel: Event | None = None,
    atx_date_ranges: list[DateRange] | dict[str, list[DateRange]] | None = None,
    *,
    atx_prns: frozenset[bytes] | None = None,
    progress: Callable[[int], None] | None = None,
) -> RepairResult:
    """Repair structural errors and implausible code/phase/Doppler slots in one pass.

    A normal epoch's satellite count is recomputed from retained valid
    records. Legitimate event flags and unaffected observation/header records
    are copied byte-for-byte. If APPROX POSITION XYZ is absent, a GPS-only
    first-epoch pseudorange SPP solution may be inserted into the header.
    If GLONASS observations are declared, the GLONASS SLOT / FRQ # block is
    checked against the daily broadcast navigation file and missing entries
    are inserted into the slot/frequency records. Missing INTERVAL,
    TIME OF FIRST OBS and TIME OF LAST OBS records are reconstructed from
    ordinary observation epochs without altering existing records. Unexpected data is removed
    and summarized only in the error log.
    When ANTEX satellite data are supplied, PRNs absent from that file are removed
    and reported separately from structural errors, except for SBAS and NavIC/IRNSS.
    Cancellation removes unpublished temporary files.
    ``progress`` optionally receives a rising percentage: the scan covers
    0-95 and the rewrite 95-99; the caller marks a returned result as 100.
    """
    path = Path(source_path)
    if path.suffix.lower() == ".crx" or re.fullmatch(r"\.\d{2}d", path.suffix, re.I):
        raise RinexRepairError("Compact RINEX needs decompression; only plain files are supported.")
    _cancel_if_requested(cancel)
    atx_index = (
        atxProcessor.BuildRangeIndex(atx_date_ranges)
        if atx_date_ranges is not None else None
    )
    with path.open("rb", buffering=1024 * 1024) as source:
        original_stat = os.fstat(source.fileno())
        (
            repaired,
            bad_lines,
            unexpected,
            corrected_values,
            range_epochs,
            approx_repair,
            glonass_repair,
            time_repair,
            duplicates,
            undefined_antex,
        ) = _scan(
            source, path, cancel, atx_index, atx_prns,
            _byte_progress(progress, original_stat.st_size, 0, 95),
        )
        after_scan_stat = os.fstat(source.fileno())
    _cancel_if_requested(cancel)
    if (original_stat.st_size, original_stat.st_mtime_ns) != (
        after_scan_stat.st_size, after_scan_stat.st_mtime_ns
    ):
        raise RinexRepairError("Input file changed while scanning; no repair was written.")
    body_repairs = bool(repaired or bad_lines or corrected_values or duplicates or undefined_antex)
    header_repairs = (
        approx_repair.fixed
        or glonass_repair.fixed
        or time_repair.fixed
    )
    if not body_repairs and not header_repairs:
        return RepairResult(
            repaired=False,
            approx_position_missing=approx_repair.missing,
            approx_position_fixed=False,
            approx_position_message=approx_repair.message,
            glonass_frequency_missing=glonass_repair.missing,
            glonass_frequency_fixed=False,
            glonass_frequency_message=glonass_repair.message,
            time_interval_missing=time_repair.missing,
            time_interval_fixed=False,
            time_interval_message=time_repair.message,
        )

    output, log_path = _reserve_names(path)
    create_log = body_repairs
    temp_output: Path | None = None
    temp_log: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=".rinex_repair_", suffix=".tmp", delete=False
        ) as dest:
            temp_output = Path(dest.name)
            time_insertions = dict(time_repair.insertions)
            duplicate_ranges = {item.removed.offset: item.removed.end for item in duplicates}
            rewrite_report = _byte_progress(progress, original_stat.st_size, 95, 99)
            with path.open("rb", buffering=1024 * 1024) as src:
                while True:
                    _cancel_if_requested(cancel)
                    position = src.tell()
                    if rewrite_report is not None:
                        rewrite_report(position)
                    if position in duplicate_ranges:
                        src.seek(duplicate_ranges[position])
                        continue
                    line = src.readline()
                    if not line:
                        break
                    for time_line in time_insertions.get(position, ()):
                        dest.write(time_line)
                    if (
                        approx_repair.fixed
                        and approx_repair.line is not None
                        and approx_repair.insertion_offset == position
                    ):
                        dest.write(approx_repair.line)
                    if (
                        glonass_repair.fixed
                        and glonass_repair.lines
                        and glonass_repair.insertion_offset == position
                    ):
                        for slot_line in glonass_repair.lines:
                            dest.write(slot_line)
                    if (
                        glonass_repair.fixed
                        and position in glonass_repair.remove_offsets
                    ):
                        continue
                    if position in bad_lines or position in undefined_antex:
                        continue
                    change = repaired.get(position)
                    if change is not None:
                        # Only the I3 satellite count at columns 33–35 changes.
                        line = line[:32] + f"{change.retained_count:3d}".encode("ascii") + line[35:]
                    else:
                        line = corrected_values.get(position, line)
                    dest.write(line)

        _cancel_if_requested(cancel)
        current_stat = path.stat()
        if (original_stat.st_size, original_stat.st_mtime_ns) != (
            current_stat.st_size, current_stat.st_mtime_ns
        ):
            raise RinexRepairError("Input file changed during rewriting; no repair was written.")
        if create_log:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="ascii", newline="\n", dir=path.parent,
                prefix=".rinex_repair_log_", suffix=".tmp", delete=False
            ) as report:
                temp_log = Path(report.name)
                for duplicate in duplicates:
                    timestamp = duplicate.removed.header[2:29].decode("ascii").strip()
                    report.write(
                        f"{timestamp} duplicate epoch removed at byte {duplicate.removed.offset}; "
                        f"{duplicate.reason} (selected occurrence byte {duplicate.kept_offset})\n"
                    )
                for repaired_epoch in repaired.values():
                    if repaired_epoch.structural:
                        report.write(repaired_epoch.log_line + "\n")
                for record_offset, record in undefined_antex.items():
                    timestamp = record.epoch_header[2:29].decode("ascii").strip()
                    report.write(
                        f"{timestamp}  -{record.satellite.decode('ascii')} "
                        f"Undefined PRN in ANTEX file (removed); input byte {record_offset}\n"
                    )
                # For out-of-range data, log the epoch date followed by each
                # affected GNSS PRN once, in the order encountered in the epoch.
                # Measurement values and frequency details are intentionally omitted.
                for epoch_date, satellites in range_epochs:
                    prns = "; ".join(f"-{satellite}" for satellite in satellites)
                    report.write(
                        epoch_date + (f"  {prns}" if prns else "") + "\n"
                    )
                for block in unexpected:
                    description = (
                        "unexpected block of metadata"
                        if block.has_header_metadata
                        else "unexpected data outside a valid RINEX epoch or event"
                    )
                    line_range = (
                        str(block.first_line)
                        if block.first_line == block.last_line
                        else f"{block.first_line}-{block.last_line}"
                    )
                    context = (
                        f"; preceding epoch: {block.previous_epoch}"
                        if block.previous_epoch else ""
                    )
                    report.write(
                        f"{description}: input lines {line_range} "
                        f"({block.last_line - block.first_line + 1} records removed)"
                        f"{context}\n"
                    )
        _cancel_if_requested(cancel)
        # Check again before publishing, so canceled runs never leave a
        # partial fixed file. Both temp files are on the destination volume.
        if output.exists() or (create_log and log_path.exists()):
            raise RinexRepairError("Repair output names became occupied during processing.")
        os.replace(temp_output, output)
        temp_output = None
        published_log: Path | None = None
        if create_log:
            try:
                assert temp_log is not None
                os.replace(temp_log, log_path)
                temp_log = None
                published_log = log_path
            except OSError:
                output.unlink(missing_ok=True)
                raise
        return RepairResult(
            repaired=True,
            output_path=output,
            log_path=published_log,
            affected_epochs=len(repaired),
            structural_repairs=(
                any(item.structural for item in repaired.values()) or bool(bad_lines)
            ),
            duplicate_epochs=len(duplicates),
            undefined_antex_records=len(undefined_antex),
            out_of_range_epochs=len(range_epochs),
            approx_position_missing=approx_repair.missing,
            approx_position_fixed=approx_repair.fixed,
            approx_position_message=approx_repair.message,
            glonass_frequency_missing=glonass_repair.missing,
            glonass_frequency_fixed=glonass_repair.fixed,
            glonass_frequency_message=glonass_repair.message,
            time_interval_missing=time_repair.missing,
            time_interval_fixed=time_repair.fixed,
            time_interval_message=time_repair.message,
        )
    finally:
        if temp_output is not None:
            temp_output.unlink(missing_ok=True)
        if temp_log is not None:
            temp_log.unlink(missing_ok=True)
