"""Dual-frequency Doppler ROTI from the supplied Doppler_Index_1sn MATLAB script."""

import asyncio
import math
import re

import numpy as np

from rinex_diagnosis.atxProcessor import atxProcessor
from rinex_diagnosis.BasicHandler import get_special_event_record_count
from rinex_diagnosis.CycleSlips import CycleSlips
from rinex_diagnosis.FrequencyUtils import FrequencyUtils
from rinex_diagnosis.gui.tabs.roti_navigation import prepare_roti_navigation_async
from rinex_diagnosis.ParseEpochLine import RinexUtils
from rinex_diagnosis.rinex.observation_bounds import DOPPLER_RANGE
from rinex_diagnosis.ROTI import (
    DOPPLER_COMPUTE_END,
    DOPPLER_SCAN_END,
    NAVIGATION_PERCENT,
    RotiSeries,
    _daily_sampling,
    _progress_reporter,
    _sampling_spacing_bounds,
    _write_workbook,
    detect_sampling_interval,
    workbook_path_for,
)
from rinex_diagnosis.TurboEdit import SPEED_OF_LIGHT, TurboEditFrequency


def validate_doppler_configuration(frequencies, systems):
    """Read two Dxx observations on distinct supported bands per selected GNSS."""
    configs = {}
    errors = []
    for system in systems:
        groups = FrequencyUtils.ObservationGroups(frequencies.get(system, [])) or [[]]
        alternatives = []
        for index, values in enumerate(groups, 1):
            label = system if len(groups) == 1 else f"{system} alternative {index}"
            if len(values) != 2 or any(not re.fullmatch(r"D\d[A-Z]", obs) for obs in values):
                errors.append(f"{label}: configure exactly two Doppler observations, e.g. D1C D2W.")
                continue
            if values[0][1] == values[1][1]:
                errors.append(
                    f"{label}: Doppler observations must use two different frequency bands."
                )
                continue
            unsupported = [obs for obs in values if not TurboEditFrequency.is_supported_observation(
                system, "L" + obs[1:]
            )]
            if unsupported:
                errors.append(
                    f"{label}: unsupported Doppler observation(s): {', '.join(unsupported)}."
                )
                continue
            alternatives.append(tuple(values))
        if alternatives:
            configs[system] = alternatives[0] if len(groups) == 1 else tuple(alternatives)

    if errors:
        raise ValueError("\n".join(errors))
    return configs


def _resolve_doppler_configs(configs, header):
    frequencies = {}
    for system, values in configs.items():
        groups = [values] if isinstance(values[0], str) else values
        frequencies[system] = " or ".join(" ".join(group) for group in groups).split()
    try:
        return FrequencyUtils.ResolveForHeader(frequencies, header, require_available=True)
    except ValueError as error:
        raise ValueError("Missing configured Doppler observations in RINEX header: "
                         + str(error)) from error


def check_doppler_header(file_path, configs):
    """Reject configured Doppler signals absent from this RINEX header."""
    header = CycleSlips._read_header_observation_types_only(file_path)
    _resolve_doppler_configs(configs, header)
    return header


def _doppler_within_range(value) -> bool:
    """Inclusive DOPPLER_RANGE check (Hz), the same limits RINEX Repair uses."""
    return DOPPLER_RANGE[0] <= value <= DOPPLER_RANGE[1]


def check_doppler_availability(file_path, configs, date_ranges, antex_prns=None):
    """Require a finite, nonzero, in-range configured pair on one PRN in the first ten epochs."""
    message = "The corresponding RINEX has no valid dual-frequency doppler observations."
    try:
        header = check_doppler_header(file_path, configs)
    except ValueError as error:
        raise ValueError(message + "\n" + str(error)) from error
    configs = _resolve_doppler_configs(configs, header)
    prepared = {
        system: tuple((obs, header[system].index(system + "_" + obs)) for obs in observations)
        for system, observations in configs.items()
    }
    ranges = atxProcessor.BuildRangeIndex(date_ranges)

    def valid_record(record, epoch):
        if not record or epoch is None or not CycleSlips._valid_satellite_line(record):
            return False
        satellite = CycleSlips._normalize_satellite_id(record[:3])
        if antex_prns is not None and satellite not in antex_prns:
            return False
        system, _ = CycleSlips._resolve_constellation_group_and_block(
            satellite, epoch.EpochDate, ranges,
        )
        if system not in prepared:
            return False
        values = CycleSlips._extract_turboedit_observations(record, prepared[system])
        return values is not None and all(map(_doppler_within_range, values.values()))

    with open(file_path, "r", encoding="utf-8-sig") as reader:
        for line in reader:
            if "END OF HEADER" in line:
                break
        epoch = None
        epoch_count = 0
        record = ""
        for raw_line in reader:
            line = raw_line.rstrip("\r\n")
            if line.startswith(">"):
                if valid_record(record, epoch):
                    return
                record = ""
                if epoch_count >= 10:
                    break
                special_count = get_special_event_record_count(line)
                if special_count is not None:
                    for _ in range(special_count):
                        next(reader, None)
                    epoch = None
                    continue
                epoch = RinexUtils.ParseVisibilityEpoch(line)
                if epoch is not None:
                    epoch_count += 1
            elif epoch is not None:
                if line.startswith("   ") and record:
                    record += line[3:]
                else:
                    if valid_record(record, epoch):
                        return
                    record = line
        if valid_record(record, epoch):
            return
    raise ValueError(message + "\nNo valid pair was found in the first 10 observation epochs.")


def compute_doppler_index(
    epochs, doppler1, doppler2, f1, f2, window_minutes, *, sampling_seconds=None, cancel_event=None
) -> RotiSeries:
    """Doppler in Hz; each full window is tagged at its last observed epoch.

    A window requires consecutive valid Doppler pairs at the nominal sampling
    interval and cannot mix different GLONASS frequency slots. A pair is invalid
    when either Doppler is zero, non-finite or outside DOPPLER_RANGE (inclusive).
    """
    CycleSlips._throw_if_canceled(cancel_event)
    if not math.isfinite(window_minutes) or window_minutes <= 0:
        raise ValueError("Moving window (min) must be a finite positive number.")
    epochs = list(epochs)
    size = len(epochs)
    if len(doppler1) != size or len(doppler2) != size:
        raise ValueError("Epoch and Doppler arrays must have the same length.")
    frequencies1 = np.broadcast_to(np.asarray(f1, dtype=float), (size,))
    frequencies2 = np.broadcast_to(np.asarray(f2, dtype=float), (size,))
    first = {}
    for index, epoch in enumerate(epochs):
        first.setdefault(epoch, index)
    times = sorted(first)
    indices = [first[epoch] for epoch in times]
    interval = detect_sampling_interval(times) if sampling_seconds is None else sampling_seconds
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("The sampling interval must be a finite positive number.")
    count = int(math.floor(window_minutes * 60 / interval + 0.5))
    if count < 1:
        raise ValueError("Moving window is too short to contain one Doppler sample.")
    d1 = np.asarray(doppler1, dtype=float)[indices]
    d2 = np.asarray(doppler2, dtype=float)[indices]
    f1, f2 = frequencies1[indices], frequencies2[indices]
    low, high = DOPPLER_RANGE
    valid = (
        np.isfinite(d1) & np.isfinite(d2) & (d1 != 0) & (d2 != 0)
        & (d1 >= low) & (d1 <= high) & (d2 >= low) & (d2 <= high)
        & np.isfinite(f1) & np.isfinite(f2) & (f1 > 0) & (f2 > 0) & (f1 != f2)
    )
    times = [epoch for epoch, good in zip(times, valid) if good]
    d1, d2, f1, f2 = d1[valid], d2[valid], f1[valid], f2[valid]
    if len(times) < count:
        return RotiSeries((), (), interval, count, ())
    min_spacing, max_spacing = _sampling_spacing_bounds(interval)
    spacings = np.fromiter(
        ((times[i] - times[i - 1]).total_seconds() for i in range(1, len(times))),
        dtype=float, count=len(times) - 1,
    )
    # Equal run IDs at the two ends mean every spacing in the window passed.
    run_ids = np.zeros(len(times), dtype=np.intp)
    np.cumsum((spacings < min_spacing) | (spacings > max_spacing), out=run_ids[1:])
    consecutive = run_ids[count - 1:] == run_ids[:len(times) - count + 1]
    delta = d1 * (SPEED_OF_LIGHT / f1) - d2 * (SPEED_OF_LIGHT / f2)
    windows = np.lib.stride_tricks.sliding_window_view(delta, count)
    slots1 = np.lib.stride_tricks.sliding_window_view(f1, count)
    slots2 = np.lib.stride_tricks.sliding_window_view(f2, count)
    results = np.full(len(windows), np.nan)
    chunk = max(1, min(2048, 262144 // count))
    for start in range(0, len(windows), chunk):
        CycleSlips._throw_if_canceled(cancel_event)
        block = windows[start : start + chunk]
        same_slot = (
            np.all(slots1[start : start + chunk] == f1[start : start + len(block), None], axis=1)
            & np.all(slots2[start : start + chunk] == f2[start : start + len(block), None], axis=1)
        )
        # Preserve MATLAB's mean-square formula, including its clamp at zero.
        variance = np.maximum(np.mean(block**2, axis=1) - np.mean(block, axis=1)**2, 0.0)
        a, b = f1[start : start + len(block)], f2[start : start + len(block)]
        # abs makes the generalized index independent of the configured band order.
        factor = np.abs(a**2 * b**2 / (a**2 - b**2))
        values = (1 / 40.3) * factor * np.sqrt(variance) / 1e16 * 60
        valid_windows = same_slot & consecutive[start : start + len(block)]
        results[start : start + len(block)] = np.where(valid_windows, values, np.nan)
    return RotiSeries(
        tuple(times[count - 1:]),
        tuple(float(value) if math.isfinite(value) else None for value in results),
        interval, count, (),
    )


def process_doppler_file(
    file_path, frequencies, systems, cutoff, window_minutes, date_ranges, cancel_event=None,
    *, navigation=None, antex_prns: frozenset[str] | None = None, progress=None,
) -> str:
    """Extract selected Dxx pairs, compute each PRN/date, and reuse the ROTI exporter.

    ``progress`` optionally receives rising whole percentages up to 99.
    """
    if progress is not None:
        progress(0)
    configs = validate_doppler_configuration(frequencies, systems)
    check_doppler_header(file_path, configs)
    if any(system in systems for system in ("C2", "C3")) and not date_ranges:
        raise ValueError("BeiDou processing requires an ATX File with time-valid ANTEX ranges.")
    observation_data = CycleSlips._read_file_and_header(file_path, cancel_event)
    if navigation is None:
        navigation = asyncio.run(prepare_roti_navigation_async(
            [file_path], systems, cutoff, cancel_event=cancel_event, date_ranges=date_ranges,
            observation_data={file_path: observation_data},
        )).get(file_path)
    lines, index, header, _ = observation_data
    if progress is not None:
        progress(NAVIGATION_PERCENT)
    body_start = index
    scan = _progress_reporter(
        progress, len(lines) - body_start, NAVIGATION_PERCENT, DOPPLER_SCAN_END,
    )
    configs = _resolve_doppler_configs(configs, header)
    prepared = {
        system: tuple((obs, header[system].index(system + "_" + obs)) for obs in observations)
        for system, observations in configs.items()
    }
    ranges = atxProcessor.BuildRangeIndex(date_ranges)
    records = {}
    epochs_by_date = {}
    while index < len(lines):
        CycleSlips._throw_if_canceled(cancel_event)
        line = lines[index]
        special = get_special_event_record_count(line)
        if special is not None:
            index += special + 1
            continue
        info = RinexUtils.ParseVisibilityEpoch(line)
        index += 1
        if info is None:
            continue
        epoch = info.EpochDate
        if scan is not None:
            scan(index - body_start)
        epochs_by_date.setdefault(epoch.date(), set()).add(epoch)
        while index < len(lines) and not lines[index].startswith(">"):
            data_line = lines[index]
            index += 1
            if not CycleSlips._valid_satellite_line(data_line):
                continue
            while index < len(lines) and lines[index].startswith("   "):
                data_line += lines[index][3:]
                index += 1
            satellite = CycleSlips._normalize_satellite_id(data_line[:3])
            if antex_prns is not None and satellite not in antex_prns:
                continue
            system, _ = CycleSlips._resolve_constellation_group_and_block(satellite, epoch, ranges)
            if system not in prepared:
                continue
            if cutoff is not None:
                elevation = navigation.satellite_elevation(satellite, epoch)
                if elevation is None or elevation < cutoff:
                    continue
            values = CycleSlips._extract_turboedit_observations(data_line, prepared[system])
            if values is None:
                continue
            channel = navigation.glonass_channel(satellite, epoch) if system == "R" else None
            obs1, obs2 = configs[system]
            f1 = TurboEditFrequency.frequency_hz(system, "L" + obs1[1:], channel)
            f2 = TurboEditFrequency.frequency_hz(system, "L" + obs2[1:], channel)
            if f1 is None or f2 is None:
                continue
            key = (system, satellite, epoch.date())
            records.setdefault(key, {}).setdefault(epoch, (values[obs1], values[obs2], f1, f2))
    if scan is not None:
        scan(len(lines) - body_start)
    daily = _daily_sampling(epochs_by_date, records)
    compute = _progress_reporter(
        progress, sum(len(rows) for rows in records.values()), DOPPLER_SCAN_END,
        DOPPLER_COMPUTE_END,
    )
    computed = 0
    merged = {}
    for (system, satellite, date), rows in sorted(records.items()):
        CycleSlips._throw_if_canceled(cancel_event)
        if compute is not None:
            compute(computed)
            computed += len(rows)
        if date not in daily:
            continue
        _, interval = daily[date]
        times = sorted(rows)
        data = compute_doppler_index(
            times, *([rows[t][i] for t in times] for i in range(4)), window_minutes,
            sampling_seconds=interval, cancel_event=cancel_event,
        )
        if not data.epochs or not any(value is not None for value in data.values):
            continue
        key = (system, satellite)
        if key in merged:
            previous = merged[key]
            data = RotiSeries(
                previous.epochs + data.epochs, previous.values + data.values,
                data.sampling_seconds, data.window_samples, (),
            )
        merged[key] = data
    if compute is not None:
        compute(computed)
    if not merged:
        raise ValueError(
            "No complete Doppler ROTI windows. Check the moving window, valid Doppler pairs, "
            "cutoff and GLONASS broadcast frequency channels."
        )
    output = workbook_path_for(file_path, method="doppler")
    _write_workbook(output, merged, window_minutes, cancel_event, method="doppler",
                    progress=progress, progress_start=DOPPLER_COMPUTE_END)
    if progress is not None:
        progress(99)
    return str(output)
