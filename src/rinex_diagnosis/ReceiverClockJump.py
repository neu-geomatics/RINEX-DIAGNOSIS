"""Detection and repair of type-2/type-3 receiver clock jumps.

The implementation follows the measurement-domain RTCJC idea of Guo & Zhang
for the specific case requested by the Receiver Clock Jump module:

* pseudorange is jumpy while carrier phase remains smooth (types 2 and 3),
* only adjacent ordinary epochs are used,
* only millisecond-level jumps are considered,
* the Guo & Zhang candidate threshold k1 = 1 ms * c - 3 sigma is used,
* the integer-millisecond validation uses k2 = 1e-5 ms,
* no phase-dominant/inverse-fix branch is implemented,
* once detected, the cumulative millisecond correction is added to every
  supported carrier-phase observation from that epoch onward.

The input RINEX file is never modified.  A ``*_fixed`` RINEX is created only
when at least one clock jump is detected.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import math
from pathlib import Path
import re
from threading import Event


SPEED_OF_LIGHT = 299_792_458.0

# Guo & Zhang Eq. (4): k1 = 10^-3*c - 3*sigma.  The paper states a typical
# S-combination noise sigma of 3-5 m.  Use the conservative upper value 5 m.
S_COMBINATION_SIGMA_M = 5.0
CLOCK_JUMP_CANDIDATE_THRESHOLD_M = (
    1.0e-3 * SPEED_OF_LIGHT - 3.0 * S_COMBINATION_SIGMA_M
)

# Guo & Zhang give k2 in the 1e-4--1e-5 ms range.  Use the stricter value.
INTEGER_MILLISECOND_TOLERANCE_MS = 1.0e-5

# The paper uses the geometry-free carrier combination to exclude satellites
# with phase cycle slips before evaluating S = dP-dL. It does not prescribe a
# numeric GF threshold in the supplied article. Use a deliberately loose,
# sampling-interval-independent 100 m guard so that GF screening only removes
# very large carrier-phase discontinuities. The receiver clock-jump decision
# itself remains controlled by the Guo & Zhang k1/k2 tests.
GEOMETRY_FREE_SLIP_GUARD_M = 100.0

# Baseline dual-frequency bands used only for clock-jump detection.  All
# supported phase frequencies are repaired after a receiver-common jump is
# validated.
_BASELINE_BANDS: dict[str, tuple[str, str]] = {
    "G": ("1", "2"),       # GPS L1/L2
    "R": ("1", "2"),       # GLONASS G1/G2
    "E": ("1", "5"),       # Galileo E1/E5a
    "C": ("2", "6"),       # BeiDou B1I/B3I
    "J": ("1", "2"),       # QZSS L1/L2
    "I": ("5", "9"),       # NavIC L5/S
}

# Fixed carrier frequencies for phase repair.  The key is the RINEX frequency
# band number (the second character of an Lxx observation code).  BeiDou BDS-2
# and BDS-3 overlapping bands have the same carrier frequency, so no ANTEX
# generation split is needed for this operation.
_FIXED_BAND_HZ: dict[str, dict[str, float]] = {
    "G": {
        "1": 1575.42e6,
        "2": 1227.60e6,
        "5": 1176.45e6,
    },
    "E": {
        "1": 1575.42e6,
        "5": 1176.45e6,
        "7": 1207.140e6,
        "8": 1191.795e6,
        "6": 1278.75e6,
    },
    "C": {
        "1": 1575.42e6,
        "2": 1561.098e6,
        "5": 1176.45e6,
        "6": 1268.52e6,
        "7": 1207.140e6,
        "8": 1191.795e6,
    },
    "J": {
        "1": 1575.42e6,
        "2": 1227.60e6,
        "5": 1176.45e6,
        "6": 1278.75e6,
    },
    "I": {
        "5": 1176.45e6,
        "9": 2492.028e6,
    },
}

# GLONASS legacy G1/G2 are FDMA and therefore require the satellite-specific
# slot/frequency channel number.  Modern G1a/G2a/G3 are fixed-frequency.
_GLONASS_FDMA_HZ: dict[str, tuple[float, float]] = {
    "1": (1602.0e6, 0.5625e6),
    "2": (1246.0e6, 0.4375e6),
}
_GLONASS_FIXED_HZ: dict[str, float] = {
    "4": 1600.995e6,
    "6": 1248.06e6,
    "3": 1202.025e6,
}

_SUPPORTED_REPAIR_SYSTEMS = frozenset(_BASELINE_BANDS)


class ReceiverClockJumpError(Exception):
    """Raised when a RINEX file cannot be safely processed."""


class ReceiverClockJumpCancelled(Exception):
    """Raised when processing is canceled by the GUI."""


@dataclass(frozen=True)
class ReceiverClockJumpEvent:
    """One validated receiver-common millisecond clock jump."""

    epoch_index: int
    epoch: datetime
    jump_ms: int
    cumulative_ms: int
    valid_satellites: int


@dataclass(frozen=True)
class ReceiverClockJumpResult:
    """Result returned to the Receiver Clock Jump GUI."""

    source_path: Path
    output_path: Path | None
    log_path: Path | None
    events: tuple[ReceiverClockJumpEvent, ...]
    detection_pairs: tuple[str, ...]


@dataclass(frozen=True)
class _HeaderInfo:
    observation_types: dict[str, tuple[str, ...]]
    glonass_channels: dict[str, int]
    end_header_index: int


@dataclass(frozen=True)
class _BaselinePair:
    code_1: str
    phase_1: str
    code_2: str
    phase_2: str

    @property
    def label(self) -> str:
        return (
            f"{self.code_1}/{self.phase_1} + "
            f"{self.code_2}/{self.phase_2}"
        )


@dataclass(frozen=True)
class _EpochHeader:
    epoch: datetime
    flag: int
    record_count: int


@dataclass(frozen=True)
class _SatelliteObservation:
    satellite: str
    values: dict[str, float]


def _cancel_if_requested(cancel: Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise ReceiverClockJumpCancelled()


# Per-file percentages. Measured on a daily 30 s file, detection takes about
# two thirds and writing the fixed RINEX about one third of a run with jumps.
DETECTION_END_PERCENT = 65


def _progress_reporter(progress, total, first, last):
    """Map positions 0..total onto first..last percent; report rising values only.

    ``first`` itself is not reported: the caller or preceding stage already did.
    """
    if progress is None:
        return None
    total = max(total, 1)
    reported = first

    def report(position):
        nonlocal reported
        percent = first + min(position, total) * (last - first) // total
        if percent > reported:
            reported = percent
            progress(percent)

    return report


def _parse_epoch_header(line: str) -> _EpochHeader | None:
    if not line.startswith(">"):
        return None

    fields = line[1:35].split()
    if len(fields) < 8:
        return None

    try:
        year, month, day, hour, minute = (int(value) for value in fields[:5])
        seconds = float(fields[5])
        flag = int(fields[6])
        record_count = int(fields[7])
    except ValueError:
        return None

    whole_seconds = int(math.floor(seconds))
    fractional = seconds - whole_seconds
    # datetime cannot represent the leap-second value 60.  For log/reporting
    # retain the epoch ordering while clipping only that exceptional display.
    safe_second = min(whole_seconds, 59)
    microsecond = int(round(fractional * 1_000_000.0))
    if microsecond >= 1_000_000:
        safe_second += 1
        microsecond -= 1_000_000
    if safe_second >= 60:
        safe_second = 59
        microsecond = 999_999

    try:
        epoch = datetime(
            year,
            month,
            day,
            hour,
            minute,
            safe_second,
            microsecond,
        )
    except ValueError:
        return None

    return _EpochHeader(epoch=epoch, flag=flag, record_count=record_count)


def _parse_header(lines: list[str]) -> _HeaderInfo:
    if not lines:
        raise ReceiverClockJumpError("Empty RINEX file.")

    first = lines[0].lstrip("\ufeff")
    try:
        version = float(first[:9].strip())
    except ValueError as exc:
        raise ReceiverClockJumpError("Missing RINEX version header.") from exc

    if not 3.0 <= version < 5.0 or first[20:21] != "O":
        raise ReceiverClockJumpError(
            "Receiver Clock Jump supports plain RINEX 3.xx/4.xx observation files."
        )

    observation_types: dict[str, list[str]] = {}
    expected_counts: dict[str, int] = {}
    current_system: str | None = None
    glonass_channels: dict[str, int] = {}

    for index, raw_line in enumerate(lines):
        line = raw_line.rstrip("\r\n")
        label = line[60:80].strip() if len(line) >= 60 else ""

        if label == "SYS / # / OBS TYPES":
            system = line[:1].strip()
            if system:
                try:
                    expected_counts[system] = int(line[3:6])
                except ValueError as exc:
                    raise ReceiverClockJumpError(
                        "Invalid SYS / # / OBS TYPES header."
                    ) from exc
                observation_types[system] = []
                current_system = system
            elif current_system is None:
                raise ReceiverClockJumpError(
                    "Orphan SYS / # / OBS TYPES continuation line."
                )
            else:
                system = current_system

            observation_types[system].extend(line[6:60].split())
            expected = expected_counts[system]
            if len(observation_types[system]) >= expected:
                observation_types[system] = observation_types[system][:expected]
                current_system = None

        elif label == "GLONASS SLOT / FRQ #":
            # The record can contain several ``Rnn channel`` pairs and can be
            # continued on following records.  Only those pairs are needed.
            for prn, channel in re.findall(r"(R\d{2})\s+([+-]?\d+)", line[:60]):
                glonass_channels[prn] = int(channel)

        if label == "END OF HEADER":
            if current_system is not None:
                raise ReceiverClockJumpError(
                    "Incomplete SYS / # / OBS TYPES header."
                )
            if not observation_types:
                raise ReceiverClockJumpError(
                    "No SYS / # / OBS TYPES records were found."
                )
            return _HeaderInfo(
                observation_types={
                    system: tuple(values)
                    for system, values in observation_types.items()
                },
                glonass_channels=glonass_channels,
                end_header_index=index,
            )

    raise ReceiverClockJumpError("END OF HEADER is missing.")


def _observation_band(observation_type: str) -> str | None:
    if len(observation_type) < 2 or observation_type[0] not in {"C", "L"}:
        return None
    band = observation_type[1]
    return band if band.isdigit() else None


def _select_code_phase_for_band(
    observation_types: tuple[str, ...],
    band: str,
) -> tuple[str, str] | None:
    codes = [
        obs
        for obs in observation_types
        if obs.startswith("C") and _observation_band(obs) == band
    ]
    phases = [
        obs
        for obs in observation_types
        if obs.startswith("L") and _observation_band(obs) == band
    ]
    if not codes or not phases:
        return None

    # Prefer an exact signal match (C1C/L1C, C5X/L5X, ...).  Converted
    # RINEX-2 files often contain generic L1/L2 phases; in that case the
    # first code and phase on the requested band are used, which reproduces
    # the baseline-frequency concept without inventing a tracking attribute.
    for phase in phases:
        if len(phase) >= 3:
            exact_code = "C" + phase[1:]
            if exact_code in codes:
                return exact_code, phase

    return codes[0], phases[0]


def _build_detection_pairs(
    observation_types: dict[str, tuple[str, ...]],
) -> dict[str, _BaselinePair]:
    pairs: dict[str, _BaselinePair] = {}

    for system, (band_1, band_2) in _BASELINE_BANDS.items():
        declared = observation_types.get(system)
        if not declared:
            continue

        first = _select_code_phase_for_band(declared, band_1)
        second = _select_code_phase_for_band(declared, band_2)
        if first is None or second is None:
            continue

        pairs[system] = _BaselinePair(
            code_1=first[0],
            phase_1=first[1],
            code_2=second[0],
            phase_2=second[1],
        )

    return pairs


def _parse_satellite_observation(
    line: str,
    observation_types: tuple[str, ...],
) -> _SatelliteObservation | None:
    if len(line) < 3:
        return None

    satellite = line[:3].strip()
    if len(satellite) < 2:
        return None

    values: dict[str, float] = {}
    payload = line[3:].rstrip("\r\n")

    for index, observation_type in enumerate(observation_types):
        start = index * 16
        if start >= len(payload):
            values[observation_type] = math.nan
            continue
        field = payload[start : start + 16]
        numeric_text = field[:14].strip()
        if not numeric_text:
            values[observation_type] = math.nan
            continue
        try:
            value = float(
                numeric_text.replace("D", "E").replace("d", "e").replace(",", ".")
            )
        except ValueError:
            values[observation_type] = math.nan
        else:
            values[observation_type] = value

    return _SatelliteObservation(satellite=satellite, values=values)


def _phase_frequency_hz(
    system: str,
    satellite: str,
    phase_type: str,
    glonass_channels: dict[str, int],
) -> float | None:
    band = _observation_band(phase_type)
    if band is None:
        return None

    if system == "R":
        fdma = _GLONASS_FDMA_HZ.get(band)
        if fdma is not None:
            channel = glonass_channels.get(satellite)
            if channel is None:
                return None
            base_hz, step_hz = fdma
            return base_hz + channel * step_hz
        return _GLONASS_FIXED_HZ.get(band)

    return _FIXED_BAND_HZ.get(system, {}).get(band)


def _satellite_detection_values(
    current: _SatelliteObservation,
    previous: _SatelliteObservation,
    pair: _BaselinePair,
    glonass_channels: dict[str, int],
) -> tuple[float, float, float] | None:
    required = (
        pair.code_1,
        pair.phase_1,
        pair.code_2,
        pair.phase_2,
    )

    if any(
        not math.isfinite(current.values.get(obs, math.nan))
        or not math.isfinite(previous.values.get(obs, math.nan))
        for obs in required
    ):
        return None

    system = current.satellite[:1]
    frequency_1 = _phase_frequency_hz(
        system,
        current.satellite,
        pair.phase_1,
        glonass_channels,
    )
    frequency_2 = _phase_frequency_hz(
        system,
        current.satellite,
        pair.phase_2,
        glonass_channels,
    )
    if frequency_1 is None or frequency_2 is None:
        return None

    wavelength_1 = SPEED_OF_LIGHT / frequency_1
    wavelength_2 = SPEED_OF_LIGHT / frequency_2

    delta_phase_1_m = (
        current.values[pair.phase_1] - previous.values[pair.phase_1]
    ) * wavelength_1
    delta_phase_2_m = (
        current.values[pair.phase_2] - previous.values[pair.phase_2]
    ) * wavelength_2

    geometry_free_delta_m = delta_phase_1_m - delta_phase_2_m
    if abs(geometry_free_delta_m) > GEOMETRY_FREE_SLIP_GUARD_M:
        return None

    s_1 = (
        current.values[pair.code_1] - previous.values[pair.code_1]
    ) - delta_phase_1_m
    s_2 = (
        current.values[pair.code_2] - previous.values[pair.code_2]
    ) - delta_phase_2_m

    return s_1, s_2, geometry_free_delta_m


def _collect_epoch_satellites(
    lines: list[str],
    start_index: int,
    record_count: int,
    observation_types: dict[str, tuple[str, ...]],
) -> tuple[dict[str, _SatelliteObservation], int]:
    satellites: dict[str, _SatelliteObservation] = {}
    end_index = min(start_index + record_count, len(lines))

    for index in range(start_index, end_index):
        line = lines[index]
        satellite = line[:3].strip() if len(line) >= 3 else ""
        system = satellite[:1]
        declared = observation_types.get(system)
        if not satellite or declared is None:
            continue
        parsed = _parse_satellite_observation(line, declared)
        if parsed is not None:
            satellites[parsed.satellite] = parsed

    return satellites, end_index


def _detect_events(
    lines: list[str],
    header: _HeaderInfo,
    cancel: Event | None,
    progress=None,
) -> tuple[tuple[ReceiverClockJumpEvent, ...], dict[str, _BaselinePair]]:
    detection_pairs = _build_detection_pairs(header.observation_types)
    if not detection_pairs:
        raise ReceiverClockJumpError(
            "No supported constellation has both required baseline code/phase frequencies."
        )

    previous_satellites: dict[str, _SatelliteObservation] | None = None
    ordinary_epoch_index = -1
    cumulative_ms = 0
    events: list[ReceiverClockJumpEvent] = []

    body_start = header.end_header_index + 1
    report = _progress_reporter(
        progress, len(lines) - body_start, 0, DETECTION_END_PERCENT,
    )
    index = body_start
    while index < len(lines):
        _cancel_if_requested(cancel)
        epoch_header = _parse_epoch_header(lines[index])
        if epoch_header is None:
            index += 1
            continue
        if report is not None:
            report(index - body_start)

        if epoch_header.flag >= 2:
            index += 1 + max(epoch_header.record_count, 0)
            continue

        ordinary_epoch_index += 1
        satellites, next_index = _collect_epoch_satellites(
            lines,
            index + 1,
            epoch_header.record_count,
            header.observation_types,
        )

        if previous_satellites is not None:
            valid_values: list[tuple[float, float]] = []

            for satellite, current in satellites.items():
                previous = previous_satellites.get(satellite)
                if previous is None:
                    continue
                system = satellite[:1]
                pair = detection_pairs.get(system)
                if pair is None:
                    continue

                values = _satellite_detection_values(
                    current,
                    previous,
                    pair,
                    header.glonass_channels,
                )
                if values is None:
                    continue
                s_1, s_2, _ = values
                valid_values.append((s_1, s_2))

            if valid_values:
                # Guo & Zhang/PRIDE common-receiver validation: every valid
                # satellite must show the candidate jump on both baseline
                # frequencies.  Types 2/3 have the same sign on code-phase S.
                all_candidates = all(
                    abs(s_1) >= CLOCK_JUMP_CANDIDATE_THRESHOLD_M
                    and abs(s_2) >= CLOCK_JUMP_CANDIDATE_THRESHOLD_M
                    and ((s_1 > 0.0 and s_2 > 0.0) or (s_1 < 0.0 and s_2 < 0.0))
                    for s_1, s_2 in valid_values
                )

                if all_candidates:
                    mean_s_m = sum(
                        value
                        for pair_values in valid_values
                        for value in pair_values
                    ) / (2.0 * len(valid_values))
                    mean_ms = mean_s_m / SPEED_OF_LIGHT * 1.0e3
                    integer_ms = int(round(mean_ms))

                    if (
                        integer_ms != 0
                        and abs(mean_ms - integer_ms)
                        <= INTEGER_MILLISECOND_TOLERANCE_MS
                    ):
                        cumulative_ms += integer_ms
                        events.append(
                            ReceiverClockJumpEvent(
                                epoch_index=ordinary_epoch_index,
                                epoch=epoch_header.epoch,
                                jump_ms=integer_ms,
                                cumulative_ms=cumulative_ms,
                                valid_satellites=len(valid_values),
                            )
                        )

        previous_satellites = satellites
        index = next_index

    if report is not None:
        report(len(lines) - body_start)
    return tuple(events), detection_pairs


def _format_phase_field(value: float, original_field: str) -> str:
    formatted = f"{value:14.3f}"
    if len(formatted) > 14:
        raise ReceiverClockJumpError(
            "Corrected carrier-phase value does not fit the RINEX F14.3 field."
        )
    suffix = original_field[14:16]
    if len(suffix) < 2:
        suffix = suffix.ljust(2)
    return formatted + suffix


def _correct_satellite_line(
    line: str,
    observation_types: tuple[str, ...],
    cumulative_ms: int,
    glonass_channels: dict[str, int],
) -> str:
    if cumulative_ms == 0 or len(line) < 3:
        return line

    raw = line.rstrip("\r\n")
    newline = line[len(raw):]
    satellite = raw[:3].strip()
    system = satellite[:1]
    if system not in _SUPPORTED_REPAIR_SYSTEMS:
        return line

    mutable = raw
    for obs_index, observation_type in enumerate(observation_types):
        if not observation_type.startswith("L"):
            continue

        start = 3 + obs_index * 16
        if start >= len(mutable):
            continue
        end = min(start + 16, len(mutable))
        original_field = mutable[start:end]
        numeric_text = original_field[:14].strip()
        if not numeric_text:
            continue

        try:
            phase_cycles = float(
                numeric_text.replace("D", "E").replace("d", "e").replace(",", ".")
            )
        except ValueError as exc:
            raise ReceiverClockJumpError(
                f"Invalid phase value for {satellite} {observation_type}."
            ) from exc

        frequency_hz = _phase_frequency_hz(
            system,
            satellite,
            observation_type,
            glonass_channels,
        )
        if frequency_hz is None:
            if system == "R" and _observation_band(observation_type) in {"1", "2"}:
                raise ReceiverClockJumpError(
                    "GLONASS legacy phase correction requires GLONASS SLOT / FRQ # "
                    f"for {satellite}."
                )
            raise ReceiverClockJumpError(
                "Unsupported carrier-phase frequency in fixed RINEX: "
                f"{satellite} {observation_type}."
            )

        correction_cycles = cumulative_ms * 1.0e-3 * frequency_hz
        corrected_cycles = phase_cycles + correction_cycles
        replacement = _format_phase_field(corrected_cycles, original_field)
        mutable = mutable[:start] + replacement + mutable[end:]

    return mutable + newline


def _reserve_output_names(source_path: Path) -> tuple[Path, Path]:
    number = 1
    while True:
        suffix = "" if number == 1 else f"_{number}"
        fixed = source_path.with_name(
            f"{source_path.stem}_fixed{suffix}{source_path.suffix}"
        )
        log = source_path.with_name(
            f"{source_path.stem}_receiver_clock_jump_error_log{suffix}.txt"
        )
        if fixed != source_path and not fixed.exists() and not log.exists():
            return fixed, log
        number += 1


def _write_fixed_rinex(
    source_lines: list[str],
    header: _HeaderInfo,
    events: tuple[ReceiverClockJumpEvent, ...],
    output_path: Path,
    cancel: Event | None,
    progress=None,
) -> None:
    event_by_epoch_index = {event.epoch_index: event for event in events}
    ordinary_epoch_index = -1
    cumulative_ms = 0
    output: list[str] = []

    output.extend(source_lines[: header.end_header_index + 1])
    body_start = header.end_header_index + 1
    report = _progress_reporter(
        progress, len(source_lines) - body_start, DETECTION_END_PERCENT, 98,
    )
    index = body_start

    while index < len(source_lines):
        _cancel_if_requested(cancel)
        line = source_lines[index]
        epoch_header = _parse_epoch_header(line)
        if epoch_header is None:
            output.append(line)
            index += 1
            continue
        if report is not None:
            report(index - body_start)

        output.append(line)

        if epoch_header.flag >= 2:
            stop = min(index + 1 + max(epoch_header.record_count, 0), len(source_lines))
            output.extend(source_lines[index + 1 : stop])
            index = stop
            continue

        ordinary_epoch_index += 1
        event = event_by_epoch_index.get(ordinary_epoch_index)
        if event is not None:
            cumulative_ms = event.cumulative_ms

        stop = min(index + 1 + epoch_header.record_count, len(source_lines))
        for obs_line in source_lines[index + 1 : stop]:
            satellite = obs_line[:3].strip() if len(obs_line) >= 3 else ""
            system = satellite[:1]
            declared = header.observation_types.get(system)
            if declared is None:
                output.append(obs_line)
                continue
            output.append(
                _correct_satellite_line(
                    obs_line,
                    declared,
                    cumulative_ms,
                    header.glonass_channels,
                )
            )

        index = stop

    output_path.write_text("".join(output), encoding="utf-8", newline="")
    if report is not None:
        report(len(source_lines) - body_start)


def _write_event_log(
    events: tuple[ReceiverClockJumpEvent, ...],
    log_path: Path,
) -> None:
    # Deliberately no explanatory/header rows: the requested error log contains
    # only the jumped epochs.
    lines = [
        (
            f"{event.epoch.strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]}  "
            f"jump_ms={event.jump_ms:+d}  "
            f"cumulative_ms={event.cumulative_ms:+d}  "
            f"valid_satellites={event.valid_satellites}\n"
        )
        for event in events
    ]
    log_path.write_text("".join(lines), encoding="utf-8")


def process_receiver_clock_jumps(
    source_path: str | Path,
    cancel: Event | None = None,
    *,
    progress=None,
) -> ReceiverClockJumpResult:
    """Detect and repair only type-2/type-3 millisecond receiver clock jumps.

    ``progress`` optionally receives rising whole percentages up to 99.
    """
    path = Path(source_path)
    if not path.is_file():
        raise ReceiverClockJumpError(f"RINEX file does not exist: {path}")

    _cancel_if_requested(cancel)
    if progress is not None:
        progress(0)
    try:
        # newline="" is represented by splitlines(keepends=True): untouched
        # records can therefore be written back byte-for-byte at text level.
        with path.open("r", encoding="utf-8-sig", newline="") as stream:
            source_lines = stream.read().splitlines(keepends=True)
    except UnicodeDecodeError as exc:
        raise ReceiverClockJumpError(
            "Receiver Clock Jump requires an uncompressed text RINEX file."
        ) from exc

    header = _parse_header(source_lines)
    events, detection_pairs = _detect_events(source_lines, header, cancel, progress)

    pair_labels = tuple(
        f"{system}: {pair.label}"
        for system, pair in sorted(detection_pairs.items())
    )

    if not events:
        # Without a jump there is no fixed RINEX to write.
        if progress is not None:
            progress(99)
        return ReceiverClockJumpResult(
            source_path=path,
            output_path=None,
            log_path=None,
            events=(),
            detection_pairs=pair_labels,
        )

    fixed_path, log_path = _reserve_output_names(path)
    try:
        _write_fixed_rinex(source_lines, header, events, fixed_path, cancel, progress)
        _cancel_if_requested(cancel)
        _write_event_log(events, log_path)
    except Exception:
        fixed_path.unlink(missing_ok=True)
        log_path.unlink(missing_ok=True)
        raise
    if progress is not None:
        progress(99)

    return ReceiverClockJumpResult(
        source_path=path,
        output_path=fixed_path,
        log_path=log_path,
        events=events,
        detection_pairs=pair_labels,
    )


# Process-pool entry points.  These live outside the Qt GUI module so that
# spawn workers import only the clock-jump algorithm and standard Python APIs.
_parallel_cancel_event = None
_parallel_progress = None


def initialize_receiver_clock_jump_process(
    cancel_event: object, progress_array: object = None,
) -> None:
    """Install the cross-process cancellation flag once per spawned worker.

    ``progress_array`` is the batch's shared integer array, one slot per file.
    """
    global _parallel_cancel_event, _parallel_progress
    _parallel_cancel_event = cancel_event
    _parallel_progress = progress_array


def process_receiver_clock_jump_in_process(
    source_path: str, progress_index: int | None = None,
) -> ReceiverClockJumpResult:
    """Run the original detector/repair procedure for exactly one RINEX file."""
    array = _parallel_progress
    progress = None
    if array is not None and progress_index is not None:
        def progress(percent: int) -> None:
            array[progress_index] = percent
    return process_receiver_clock_jumps(
        source_path, _parallel_cancel_event, progress=progress,
    )
