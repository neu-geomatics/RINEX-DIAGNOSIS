"""Multi-GNSS ROTI following the supplied MATLAB phase/arc/window convention."""

import asyncio
import json
import math
import os
import re
import tempfile
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import groupby
from pathlib import Path

import numpy as np

from rinex_diagnosis.atxProcessor import atxProcessor
from rinex_diagnosis.BasicHandler import get_special_event_record_count
from rinex_diagnosis.CycleSlips import CycleSlips
from rinex_diagnosis.gui.tabs.roti_navigation import prepare_roti_navigation_async
from rinex_diagnosis.ParseEpochLine import RinexUtils
from rinex_diagnosis.rinex.observation_bounds import observation_bounds, phase_within_bounds
from rinex_diagnosis.TurboEdit import (
    SPEED_OF_LIGHT,
    TurboEditDetector,
    TurboEditFrequency,
    TurboEditPoint,
)


@dataclass(frozen=True)
class RotiSeries:
    epochs: tuple[datetime, ...]
    values: tuple[float | None, ...]
    sampling_seconds: float
    window_samples: int
    slip_epochs: tuple[datetime, ...]


def _progress_reporter(progress, total, first, last):
    """Map positions 0..total onto first..last percent; report rising values only.

    ``first`` itself is not reported: the preceding stage already ended on it.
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


# Per-file percentages. Navigation is ready at NAVIGATION_PERCENT; measured on a
# daily 30 s file, the epoch scan, the per-PRN computation and the workbook
# export take about a third each for code/phase ROTI. The Doppler computation
# is short, so its workbook export takes most of the remaining time.
NAVIGATION_PERCENT = 5
PHASE_SCAN_END, PHASE_COMPUTE_END = 35, 65
DOPPLER_SCAN_END, DOPPLER_COMPUTE_END = 40, 45


def detect_sampling_interval(epochs) -> float:
    differences = np.array([(b - a).total_seconds() for a, b in zip(epochs, epochs[1:]) if b > a])
    if not len(differences):
        raise ValueError("At least two distinct epochs are needed to determine sampling.")
    small = differences[differences <= max(10 * float(np.median(differences)), 300)]
    counts = Counter(np.floor(small * 1000 + 0.5) / 1000)
    interval = min(counts, key=lambda value: (-counts[value], value))
    if interval <= 0:
        raise ValueError("The detected sampling interval must be positive.")
    return float(interval)


def _daily_sampling(epochs_by_date, records):
    """Use the full observation timeline for each date with satellite data."""
    daily = {}
    for date in {date for _, _, date in records}:
        timeline = sorted(epochs_by_date[date])
        if len(timeline) >= 2:
            daily[date] = (timeline, detect_sampling_interval(timeline))
    return daily


def _sampling_spacing_bounds(interval):
    tolerance = min(0.01, 0.01 * interval)
    return interval - tolerance, interval + tolerance


def compute_roti(
    epochs, phase1, phase2, f1, f2, window_minutes, slip_epochs=(), *,
    sampling_seconds=None, cancel_event=None
) -> RotiSeries:
    """Phase in cycles; trailing full windows, population normalization, no bridges.

    Frequencies can be scalars or epoch-wise arrays (GLONASS). Undefined ROTI
    remains None. Slip epochs themselves are excluded, as in the MATLAB wrapper.
    """
    if not math.isfinite(window_minutes) or window_minutes <= 0:
        raise ValueError("Moving window (min) must be a finite positive number.")
    epochs = list(epochs)
    n = len(epochs)
    if len(phase1) != n or len(phase2) != n:
        raise ValueError("Epoch and carrier-phase arrays must have the same length.")
    frequency1 = np.broadcast_to(np.asarray(f1, dtype=float), (n,))
    frequency2 = np.broadcast_to(np.asarray(f2, dtype=float), (n,))
    # MATLAB sorts chronologically and keeps the first duplicate epoch.
    first = {}
    for i, epoch in enumerate(epochs):
        first.setdefault(epoch, i)
    times = sorted(first)
    indices = [first[epoch] for epoch in times]
    p1 = np.asarray(phase1, dtype=float)[indices]
    p2 = np.asarray(phase2, dtype=float)[indices]
    frequency1, frequency2 = frequency1[indices], frequency2[indices]
    interval = detect_sampling_interval(times) if sampling_seconds is None else sampling_seconds
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("The sampling interval must be a finite positive number.")
    count = int(math.floor(window_minutes * 60 / interval + 0.5))
    if count < 1:
        raise ValueError("Moving window is too short to contain one ROT sample.")
    slips = sorted(set(epoch for epoch in slip_epochs if times[0] <= epoch <= times[-1]))
    flagged = np.zeros(len(times), dtype=bool)
    tolerance = max(0.20, min(1.0, 0.05 * interval))
    for slip in slips:
        pos = bisect_left(times, slip)
        candidates = [i for i in (pos - 1, pos) if 0 <= i < len(times)]
        nearest = min(candidates, key=lambda i: (abs((times[i] - slip).total_seconds()), i))
        if abs((times[nearest] - slip).total_seconds()) <= tolerance:
            flagged[nearest] = True
    # A non-matching flag between observations still starts a fresh ambiguity arc.
    arc = [(epoch.date(), bisect_left(slips, epoch)) for epoch in times]
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        den = 40.309 * 1e16 * (1 / frequency2**2 - 1 / frequency1**2)
        stec = (SPEED_OF_LIGHT / frequency1 * p1 - SPEED_OF_LIGHT / frequency2 * p2) / den
    valid = (
        np.isfinite(stec)
        & np.isfinite(p1)
        & np.isfinite(p2)
        & np.isfinite(frequency1)
        & np.isfinite(frequency2)
        & (frequency1 > 0)
        & (frequency2 > 0)
        & (frequency1 != frequency2)
        & ~flagged
    )
    rot = np.full(len(times), np.nan)
    min_spacing, max_spacing = _sampling_spacing_bounds(interval)
    for i in range(1, len(times)):
        CycleSlips._throw_if_canceled(cancel_event)
        delta = (times[i] - times[i - 1]).total_seconds()
        if (
            valid[i]
            and valid[i - 1]
            and arc[i] == arc[i - 1]
            and min_spacing <= delta <= max_spacing
            and frequency1[i] == frequency1[i - 1]
            and frequency2[i] == frequency2[i - 1]
        ):
            rot[i] = (stec[i] - stec[i - 1]) / (delta / 60)
    roti = np.full(len(times), np.nan)
    if len(times) >= count:
        windows = np.lib.stride_tricks.sliding_window_view(rot, count)
        # Bound temporary arrays even for long, high-rate moving windows.
        chunk = max(1, min(2048, 262144 // count))
        for start in range(0, len(windows), chunk):
            CycleSlips._throw_if_canceled(cancel_event)
            block = windows[start : start + chunk]
            complete = np.all(np.isfinite(block), axis=1)
            good = block[complete]
            mean = np.sum(good, axis=1) / count
            values = np.sqrt(np.sum((good - mean[:, None]) ** 2, axis=1) / count)
            positions = start + np.flatnonzero(complete) + count - 1
            roti[positions] = values
    return RotiSeries(
        tuple(times),
        tuple(float(x) if np.isfinite(x) else None for x in roti),
        interval,
        count,
        tuple(slips),
    )


def read_turboedit_slips(file_path: str) -> dict[str, list[datetime]]:
    """Read the supplied/event-report format for any GNSS, including Rnn* labels."""
    pattern = re.compile(
        r"^(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2}(?:\.\d+)?)"
        r"\s+([GRECJI]\d{2,3})\*?\s+1\s+"
    )
    result = {}
    with open(file_path, encoding="utf-8-sig") as handle:
        for line in handle:
            match = pattern.match(line.strip())
            if match:
                epoch = datetime.fromisoformat(match[1] + " " + match[2])
                result.setdefault(match[3], []).append(epoch)
    return result


def _sheet_name(constellation: str, satellite: str) -> str:
    return f"{constellation}_{satellite}" if constellation in ("C2", "C3") else satellite


def workbook_path_for(file_path: str, *, method: str = "phase") -> Path:
    path = Path(file_path)
    suffix = ".doppler.roti.xlsx" if method == "doppler" else ".roti.xlsx"
    return path.parent / "ROTI_Output" / (path.name + suffix)


def latest_workbook_path_for(file_path: str) -> Path:
    candidates = [workbook_path_for(file_path, method=method) for method in ("phase", "doppler")]
    existing = [path for path in candidates if path.is_file()]
    return max(existing, key=lambda path: path.stat().st_mtime_ns) if existing else candidates[0]


def _write_workbook(
    path: Path, series, window_minutes: float, cancel_event, *, method: str = "phase",
    progress=None, progress_start: int = 0,
) -> None:
    # This is the application's exporter, using its existing openpyxl dependency.
    from openpyxl import Workbook
    from openpyxl.styles import Font

    # Rows fill the first 30 % of progress_start..98; the single save call,
    # which takes about 70 % of the export time, completes the band.
    row_count = sum(len(data.epochs) for data in series.values())
    report = _progress_reporter(progress, 10 * row_count, progress_start, 98)
    written = 0
    workbook = Workbook()
    workbook.remove(workbook.active)
    metadata = {"window_minutes": window_minutes, "constellations": {}, "slips": {}}
    if method == "doppler":
        metadata["method"] = "doppler"
    for (system, satellite), data in sorted(series.items()):
        CycleSlips._throw_if_canceled(cancel_event)
        name = _sheet_name(system, satellite)
        sheet = workbook.create_sheet(name)
        sheet.append(("Epoch", "ROTI_TECU_per_min"))
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        sheet.freeze_panes = "A2"
        sheet.column_dimensions["A"].width = 26
        sheet.column_dimensions["B"].width = 24
        for row, (epoch, value) in enumerate(zip(data.epochs, data.values), start=2):
            CycleSlips._throw_if_canceled(cancel_event)
            sheet.append((epoch, value))
            sheet.cell(row, 1).number_format = "yyyy-mm-dd hh:mm:ss.000"
            sheet.cell(row, 2).number_format = "0.000000"
            if report is not None:
                written += 1
                report(3 * written)
        metadata["constellations"][name] = system
        metadata["slips"][name] = [epoch.isoformat() for epoch in data.slip_epochs]
    workbook.properties.description = json.dumps(metadata)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=".roti_", suffix=".xlsx", delete=False
        ) as handle:
            temporary = Path(handle.name)
        workbook.save(temporary)
        CycleSlips._throw_if_canceled(cancel_event)
        os.replace(temporary, path)
        if report is not None:
            report(10 * row_count)
    finally:
        workbook.close()
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def process_roti_file(
    file_path,
    frequencies,
    systems,
    cutoff,
    window_minutes,
    date_ranges,
    cancel_event=None,
    *,
    navigation=None,
    antex_prns: frozenset[str] | None = None,
    progress=None,
) -> str:
    """Run unchanged Loose TurboEdit, then MATLAB-style ROTI, for each PRN/day.

    ``progress`` optionally receives rising whole percentages up to 99.
    """
    if progress is not None:
        progress(0)
    configs, errors = CycleSlips.ValidateTurboEditConfiguration(frequencies, systems)
    if errors:
        raise ValueError("\n".join(errors))
    missing = CycleSlips.GetMissingTurboEditObservations(file_path, configs, systems)
    if missing:
        raise ValueError("Missing configured observations: " + str(missing))
    observation_data = CycleSlips._read_file_and_header(file_path, cancel_event)
    if navigation is None:
        navigation = asyncio.run(
            prepare_roti_navigation_async(
                [file_path],
                systems,
                cutoff,
                cancel_event=cancel_event,
                date_ranges=date_ranges,
                require_elevation=True,
                observation_data={file_path: observation_data},
            )
        )[file_path]
    lines, index, header, _ = observation_data
    if progress is not None:
        progress(NAVIGATION_PERCENT)
    body_start = index
    scan = _progress_reporter(
        progress, len(lines) - body_start, NAVIGATION_PERCENT, PHASE_SCAN_END,
    )
    prepared = {}
    for system, config in configs.items():
        selected = CycleSlips._select_turboedit_config_for_header(
            system, config, header.get(system)
        )
        if selected is not None:
            prepared[system] = (
                selected,
                tuple(
                    (obs, header[system].index(system + "_" + obs))
                    for obs in selected.ObservationTypes
                ),
            )
    ranges = atxProcessor.BuildRangeIndex(date_ranges)
    epochs_by_date = {}
    first_epoch = None
    records = {}
    while index < len(lines):
        CycleSlips._throw_if_canceled(cancel_event)
        line = lines[index]
        special = get_special_event_record_count(line)
        if special is not None:
            index += special + 1
            continue
        info = RinexUtils.ParseVisibilityEpoch(line)
        if info is None:
            index += 1
            continue
        epoch = info.EpochDate
        if scan is not None:
            scan(index - body_start)
        if first_epoch is None:
            first_epoch = epoch
        elapsed_seconds = (epoch - first_epoch).total_seconds()
        epochs_by_date.setdefault(epoch.date(), set()).add(epoch)
        index += 1
        while index < len(lines) and not lines[index].startswith(">"):
            data_line = lines[index]
            index += 1
            if not CycleSlips._valid_satellite_line(data_line):
                continue
            satellite = CycleSlips._normalize_satellite_id(data_line[:3])
            if satellite is None:
                continue
            if antex_prns is not None and satellite not in antex_prns:
                continue
            system, block = CycleSlips._resolve_constellation_group_and_block(satellite, epoch, ranges)
            if system not in prepared:
                continue
            elevation = navigation.satellite_elevation(satellite, epoch)
            if cutoff is not None and (elevation is None or elevation < cutoff):
                continue
            config, indices = prepared[system]
            values = CycleSlips._extract_turboedit_observations(data_line, indices)
            bounds = observation_bounds(satellite.encode("ascii"), block)
            if values is not None and bounds is not None:
                (code_min, code_max), phase_limits = bounds
                if not (
                    code_min <= values[config.Code1] <= code_max
                    and code_min <= values[config.Code2] <= code_max
                    and phase_within_bounds(values[config.Phase1], phase_limits)
                    and phase_within_bounds(values[config.Phase2], phase_limits)
                ):
                    values = None  # Keep this epoch as a gap for both TurboEdit and ROTI.
            channel = navigation.glonass_channel(satellite, epoch) if system == "R" else None
            f1 = TurboEditFrequency.frequency_hz(system, config.Phase1, channel)
            f2 = TurboEditFrequency.frequency_hz(system, config.Phase2, channel)
            point = None
            phase1 = phase2 = math.nan
            if values is not None and f1 is not None and f2 is not None:
                phase1, phase2 = values[config.Phase1], values[config.Phase2]
                formed = TurboEditFrequency.form_observables(
                    phase1, phase2, values[config.Code1], values[config.Code2], f1, f2
                )
                if formed is not None:
                    point = TurboEditPoint(
                        epoch, elapsed_seconds, formed[0], formed[1], elevation
                    )
            key = (system, satellite, epoch.date())
            records.setdefault(key, {}).setdefault(epoch, (phase1, phase2, f1, f2, point))
    if scan is not None:
        scan(len(lines) - body_start)
    daily = _daily_sampling(epochs_by_date, records)
    # TurboEdit and ROTI costs grow with each PRN/day's number of epochs.
    compute = _progress_reporter(
        progress, sum(len(rows) for rows in records.values()), PHASE_SCAN_END,
        PHASE_COMPUTE_END,
    )
    computed = 0
    merged = {}
    for (system, satellite, date), rows in sorted(records.items()):
        CycleSlips._throw_if_canceled(cancel_event)
        if compute is not None:
            compute(computed)
            computed += len(rows)
        if date not in daily or len(rows) < 2:
            continue
        timeline, interval = daily[date]
        points = [rows[epoch][4] if epoch in rows else None for epoch in timeline]
        # Exactly the engine/profile used by Cycle Slip's Loose Thresholds option.
        flags = TurboEditDetector.detect(
            points, CycleSlips._median_epoch_interval(timeline), "loose"
        )
        slips = [timeline[i] for i in sorted(flags)]
        times = sorted(rows)
        data = compute_roti(
            times,
            [rows[t][0] for t in times],
            [rows[t][1] for t in times],
            [rows[t][2] if rows[t][2] is not None else math.nan for t in times],
            [rows[t][3] if rows[t][3] is not None else math.nan for t in times],
            window_minutes,
            slips,
            sampling_seconds=interval,
            cancel_event=cancel_event,
        )
        key = (system, satellite)
        if key in merged:
            previous = merged[key]
            data = RotiSeries(
                previous.epochs + data.epochs,
                previous.values + data.values,
                data.sampling_seconds,
                data.window_samples,
                previous.slip_epochs + data.slip_epochs,
            )
        merged[key] = data
    if compute is not None:
        compute(computed)
    if not merged:
        raise ValueError("No selected PRN has at least two usable observation epochs.")
    output = workbook_path_for(file_path)
    _write_workbook(output, merged, window_minutes, cancel_event,
                    progress=progress, progress_start=PHASE_COMPUTE_END)
    if progress is not None:
        progress(99)
    return str(output)


def generate_roti_plots(workbook_path: str, selected_systems, cancel_event=None) -> list[str]:
    """Per-GNSS and selected-GNSS overlay plots, retaining gaps and slip markers."""
    from matplotlib import colormaps
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.dates import DateFormatter
    from matplotlib.figure import Figure
    from openpyxl import load_workbook

    selected_systems = list(dict.fromkeys(selected_systems))
    workbook = load_workbook(workbook_path, read_only=True, data_only=True)
    try:
        metadata = json.loads(workbook.properties.description or "{}")
        grouped = {}
        for sheet in workbook:
            system = metadata.get("constellations", {}).get(sheet.title, sheet.title[:1])
            if system not in selected_systems:
                continue
            header = next(sheet.iter_rows(min_row=1, max_row=1, max_col=2, values_only=True))
            if header != ("Epoch", "ROTI_TECU_per_min"):
                raise ValueError(f"{sheet.title}: expected Epoch and ROTI_TECU_per_min columns.")
            rows = list(sheet.iter_rows(min_row=2, max_col=2, values_only=True))
            rows = [(epoch, value) for epoch, value in rows if isinstance(epoch, datetime)]
            if rows:
                grouped.setdefault(system, []).append((sheet.title, rows))
    finally:
        workbook.close()
    # A PRN sheet can omit whole epochs. Only join adjacent recorded epochs,
    # and break across outages where every selected PRN has missing rows.
    timeline = sorted({epoch for satellites in grouped.values()
                       for _, rows in satellites for epoch, _ in rows})
    preceding = {}
    previous = None
    if len(timeline) > 1:
        file_interval = detect_sampling_interval(timeline)
        for _, epochs in groupby(timeline, key=datetime.date):
            day = list(epochs)
            interval = detect_sampling_interval(day) if 1 < len(day) < len(timeline) else file_interval
            gap_limit = timedelta(seconds=1.5 * interval)
            for epoch in day:
                if previous is not None and epoch - previous <= gap_limit:
                    preceding[epoch] = previous
                previous = epoch
    names = {
        "G": "GPS",
        "R": "GLONASS",
        "E": "Galileo",
        "C2": "BDS-2",
        "C3": "BDS-3",
        "J": "QZSS",
        "I": "IRNSS",
    }
    plot_groups = list(grouped.items())
    if len(selected_systems) > 1:
        combined_system = "GNSS_" + "+".join(selected_systems)
        names[combined_system] = "+".join(names.get(code, code) for code in selected_systems)
        combined_satellites = [
            satellite for satellites in grouped.values() for satellite in satellites
        ]
        plot_groups.append((combined_system, combined_satellites))
    results = []
    output_dir = Path(workbook_path).parent / "plots"
    for system, satellites in plot_groups:
        CycleSlips._throw_if_canceled(cancel_event)
        if not any(value is not None for _, rows in satellites for _, value in rows):
            continue
        # A two-column legend for many PRNs can exceed the canvas height,
        # causing constrained_layout to collapse the data axes vertically.
        legend_columns = max(2, math.ceil(len(satellites) / 20))
        figure_width = 14.5 + 0.9 * (legend_columns - 2)
        figure = Figure(figsize=(figure_width, 6.5), layout="constrained")
        FigureCanvasAgg(figure)
        axes = figure.subplots()
        slip_times = set()
        maximum = 0.0
        for index, (label, rows) in enumerate(satellites):
            CycleSlips._throw_if_canceled(cancel_event)
            prn = int(re.search(r"\d+$", label)[0])
            color = (
                colormaps["turbo"](index / max(1, len(satellites) - 1))
                if system.startswith("GNSS_")
                else colormaps["tab20"]((prn - 1) % 20)
            )
            times, values = [], []
            for epoch, value in rows:
                if times and preceding.get(epoch) != times[-1]:
                    times.append(epoch)
                    values.append(math.nan)
                times.append(epoch)
                values.append(float(value) if value is not None else math.nan)
            axes.plot(times, values, color=color, linewidth=2.6, label=label)
            maximum = max(maximum, max((x for x in values if math.isfinite(x)), default=0))
            slip_times.update(
                datetime.fromisoformat(t) for t in metadata.get("slips", {}).get(label, [])
            )
        for epoch in sorted(slip_times):
            axes.axvline(epoch, color="0.75", linestyle=":", linewidth=0.5)
        window = metadata.get("window_minutes", "")
        method_label = " (Doppler)" if metadata.get("method") == "doppler" else ""
        axes.set_title(
            f"{names.get(system, system)} ROTI{method_label} | {window}-min moving window",
            fontsize=16, fontweight="bold",
        )
        axes.set_xlabel("Epoch", fontsize=14, fontweight="bold")
        axes.set_ylabel("ROTI (TECU/min)", fontsize=14, fontweight="bold")
        axes.set_ylim(0, maximum * 1.05 if maximum > 0 else 1)
        axes.xaxis.set_major_formatter(DateFormatter("%Y-%m-%d\n%H:%M"))
        for label in [*axes.get_xticklabels(), *axes.get_yticklabels(), axes.yaxis.get_offset_text()]:
            label.set_fontsize(12)
            label.set_fontweight("bold")
        axes.grid(True, alpha=0.4)
        axes.legend(
            loc="center left", bbox_to_anchor=(1.01, 0.5), ncols=legend_columns, title="PRN",
            prop={"size": 12, "weight": "bold"}, title_fontproperties={"size": 13, "weight": "bold"},
            columnspacing=1.2, handlelength=1.8,
        )
        output_dir.mkdir(parents=True, exist_ok=True)
        output = output_dir / (Path(workbook_path).stem + f".{system}_ROTI_combined.png")
        temporary = output.with_suffix(".png.tmp")
        try:
            figure.savefig(temporary, format="png", dpi=180)
            CycleSlips._throw_if_canceled(cancel_event)
            os.replace(temporary, output)
        finally:
            temporary.unlink(missing_ok=True)
            figure.clear()
        results.append(str(output))
    if not results:
        raise ValueError("No complete ROTI windows are available for the selected GNSS.")
    return results


_process_cancel = None
_process_progress = None


def initialize_roti_process(cancel_event, navigation_lock=None, progress_array=None) -> None:
    from rinex_diagnosis.gui.tabs.roti_navigation import set_roti_navigation_lock

    global _process_cancel, _process_progress
    _process_cancel = cancel_event
    _process_progress = progress_array
    set_roti_navigation_lock(navigation_lock)


def _process_percent(progress_index):
    """Write this file's percentage into the batch's shared array slot."""
    array = _process_progress
    if array is None or progress_index is None:
        return None

    def report(percent):
        array[progress_index] = percent

    return report


def process_roti_in_process(
    file_path, frequencies, systems, cutoff, window_minutes, date_ranges, antex_prns=None,
    progress_index=None,
):
    return process_roti_file(
        file_path, frequencies, systems, cutoff, window_minutes, date_ranges, _process_cancel,
        antex_prns=antex_prns, progress=_process_percent(progress_index),
    )


def process_doppler_in_process(
    file_path, frequencies, systems, cutoff, window_minutes, date_ranges, antex_prns=None,
    progress_index=None,
):
    from rinex_diagnosis.DopplerROTI import process_doppler_file

    return process_doppler_file(
        file_path, frequencies, systems, cutoff, window_minutes, date_ranges, _process_cancel,
        antex_prns=antex_prns, progress=_process_percent(progress_index),
    )
