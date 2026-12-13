import asyncio
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from datetime import datetime, timedelta
import math
import multiprocessing
import os
from pathlib import Path
from types import SimpleNamespace


from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QMessageBox,
    QProgressDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from rinex_diagnosis.atxProcessor import atxProcessor
from rinex_diagnosis.BasicHandler import get_special_event_record_count
from rinex_diagnosis.CycleSlipReport import CycleSlipReport
from rinex_diagnosis.CycleSlips import CycleSlips
from rinex_diagnosis.gui.observation_import import (
    ensure_imported_observations,
    release_imported_observations,
)
from rinex_diagnosis.gVar import gVar
from rinex_diagnosis.OrbFileMapper import OrbFileMapper
from rinex_diagnosis.ParseEpochLine import RinexUtils
from rinex_diagnosis.rinex.observation_bounds import observation_bounds, phase_within_bounds
from rinex_diagnosis.RinexNavParser import RinexNavParser
from rinex_diagnosis.gui.tabs.cycle_slip_workflow import (
    CycleSlipWorkflowMixin,
)
from rinex_diagnosis.gui.widgets.file_table import FileTable
from rinex_diagnosis.gui.widgets.gnss_selector import GnssSelector


def _cycle_elevation_pdf_in_process(
    file_path: str,
    report_path: str,
    pdf_path: str,
    selected_systems: set[str],
    cutoff: int | None,
    date_ranges: list,
    report_mode: str,
) -> str:
    """Read, compute, and write one RINEX PDF entirely in a spawned worker."""
    rinex = Path(file_path)
    output = Path(pdf_path)
    temporary = output.with_suffix(".pdf.tmp")
    try:
        events = CycleSlipTab._read_cycle_slip_events(
            Path(report_path), selected_systems, cutoff,
        )
        # The reader only needs the selected ANTEX ranges, not a Qt widget.
        data = SimpleNamespace(atx_date_ranges=date_ranges)
        series, first, last, gap = CycleSlipTab._read_cycle_plot_observations(
            data, rinex, selected_systems, cutoff,
        )
        if cutoff is not None:
            filtered = {}
            for key, epochs in events.items():
                kept = epochs.intersection(series.get(key, {}).get("times", ()))
                if kept:
                    filtered[key] = kept
            events = filtered
        if not series:
            raise ValueError(
                "No valid phase observations for the selected GNSS systems."
            )
        CycleSlipTab._write_cycle_slip_elevation_pdf(
            temporary, rinex.name, report_mode, series, events,
            first, last, gap,
        )
        temporary.replace(output)
        return str(output)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


class CycleSlipTab(CycleSlipWorkflowMixin, QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        # Keep the Cycle Slip ANTEX selection independent from the other
        # processing tabs. The application startup initializes this selection
        # with the default ANTEX file, and the user can replace it from this
        # tab without changing another module's active ANTEX file.
        self.atx_source_path: str | None = None
        self.atx_formatted_path: str | None = None
        self.atx_date_ranges: list = []

        root_layout = QHBoxLayout(self)

        left_panel = QWidget()
        # The two TurboEdit option labels are intentionally descriptive.
        # Keep the Cycle Slip control panel wide enough to display the full
        # Strict/Loose Thresholds text instead of clipping the radio labels.
        left_panel.setFixedWidth(365)
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 0, 0)

        self.gnss_selector = GnssSelector()
        left_layout.addWidget(self.gnss_selector)

        file_buttons = QHBoxLayout()

        self.import_button = QPushButton(
            "Import\nObservation Files"
        )
        self.import_button.setMinimumHeight(55)

        self.clear_button = QPushButton("Clear List")
        self.clear_button.setMinimumHeight(55)

        file_buttons.addWidget(self.import_button)
        file_buttons.addWidget(self.clear_button)
        left_layout.addLayout(file_buttons)

        # ANTEX is required to distinguish time-valid BDS-2 and BDS-3
        # satellites. Use the same compact selector layout as the other
        # diagnosis modules.
        atx_layout = QHBoxLayout()
        atx_label = QLabel("ATX File")
        self.atx_file = QLineEdit()
        self.atx_file.setReadOnly(True)
        self.atx_button = QPushButton("...")
        self.atx_button.setFixedWidth(30)

        atx_layout.addWidget(atx_label)
        atx_layout.addWidget(self.atx_file)
        atx_layout.addWidget(self.atx_button)
        left_layout.addLayout(atx_layout)

        options_group = QGroupBox("Options")
        options_layout = QVBoxLayout(options_group)

        self.lli_radio = QRadioButton(
            "Loss of Lock Indicator (LLI)"
        )
        self.lli_radio.setChecked(True)
        options_layout.addWidget(self.lli_radio)

        self.turboedit_radio = QRadioButton(
            "TurboEdit (LFBMWA + MSTPIR + Strict Thresholds)"
        )
        self.turboedit_radio.setToolTip(
            "Dual-frequency code+phase cycle-slip detection using the "
            "original strict TurboEdit thresholds."
        )
        options_layout.addWidget(self.turboedit_radio)

        self.turboedit_loose_radio = QRadioButton(
            "TurboEdit (LFBMWA + MSTPIR + Loose Thresholds)"
        )
        self.turboedit_loose_radio.setToolTip(
            "The same TurboEdit processing algorithm using looser "
            "thresholds for high-ionospheric-activity/scintillation periods."
        )
        options_layout.addWidget(self.turboedit_loose_radio)

        # GF + HMW and Triple Frequencies remain intentionally absent.
        left_layout.addWidget(options_group)

        frequency_group = QGroupBox("Frequency Config")
        frequency_layout = QVBoxLayout(frequency_group)

        self.frequency_config_button = QPushButton(
            "Frequency Config File"
        )
        self.frequency_file_label = QLabel("Frequency File")

        frequency_layout.addWidget(
            self.frequency_config_button
        )
        frequency_layout.addWidget(
            self.frequency_file_label
        )
        left_layout.addWidget(frequency_group)

        cutoff_row = QHBoxLayout()

        self.cutoff_label = QLabel("Cut-Off")

        # Blank means the original LLI-only behavior (no elevation filter).
        # A non-negative integer enables the elevation cutoff for LLI.
        self.cutoff_edit = QLineEdit()
        self.cutoff_edit.setFixedWidth(50)
        self.cutoff_edit.setPlaceholderText("opt.")
        self.cutoff_edit.setToolTip(
            "Leave blank for no elevation cut-off; "
            "enter a non-negative integer to apply one."
        )

        cutoff_row.addWidget(self.cutoff_label)
        cutoff_row.addWidget(self.cutoff_edit)
        cutoff_row.addStretch()
        left_layout.addLayout(cutoff_row)

        self.parallel_checkbox = QCheckBox("Multi-Core Processing")
        self.parallel_checkbox.setChecked(False)
        self.parallel_checkbox.setToolTip(
            "Process independent RINEX files on separate CPU processes; "
            "reserve one logical CPU for the operating system."
        )
        left_layout.addWidget(self.parallel_checkbox)

        # The Thresholds control belonged to the removed GF+HMW algorithm
        # and is intentionally absent from the LLI-only GUI.

        process_buttons = QHBoxLayout()

        self.start_button = QPushButton("START\nPROCESS")
        self.start_button.setMinimumHeight(44)

        self.cancel_button = QPushButton("Terminate Process")
        self.cancel_button.setMinimumHeight(44)

        process_buttons.addWidget(self.start_button)
        process_buttons.addWidget(self.cancel_button)
        left_layout.addLayout(process_buttons)

        self.cycle_plot_button = QPushButton(
            "Generate cycle slip-elev\nplots of the selected RINEX"
        )
        self.cycle_plot_button.setMinimumHeight(54)
        left_layout.addWidget(self.cycle_plot_button)
        left_layout.addStretch()

        self.file_table = FileTable(
            ["File Name", "Start Epoch", "Status", "Progress"]
        )
        self.file_table.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self.file_table.setColumnWidth(1, 160)
        # Status takes the spare width; the trailing Progress column stays narrow.
        table_header = self.file_table.horizontalHeader()
        table_header.setStretchLastSection(False)
        table_header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.file_table.setColumnWidth(3, 80)

        root_layout.addWidget(left_panel)
        root_layout.addWidget(self.file_table, 1)

        self._initialize_cycle_slip_workflow()
        self.cycle_plot_button.clicked.connect(
            self.generateCycleSlipElevationPlots_Click
        )

    def SetAtxSelection(
        self,
        sourcePath: str | None,
        formattedPath: str | None,
        dateRanges: list,
    ) -> None:
        """Set the ANTEX data used only by the Cycle Slip module."""
        self.atx_source_path = sourcePath
        self.atx_formatted_path = formattedPath
        self.atx_date_ranges = list(dateRanges or [])

        displayPath = sourcePath or formattedPath or ""
        self.atx_file.setText(
            Path(displayPath).name if displayPath else ""
        )
        self.atx_file.setToolTip(displayPath)

    @staticmethod
    def _read_cycle_slip_events(
        report_path: Path,
        selected_systems: set[str],
        cutoff_input: int | None = None,
    ) -> dict[tuple[str, str], set[datetime]]:
        """Read event epochs from either existing LLI or TurboEdit report.

        When a plot cutoff is active, apply it to the elevation stored in the
        report as well. This prevents an older/no-cutoff report from drawing
        a flag below the cutoff selected for the PDF.
        """
        report_names = {
            name: code for code, name in CycleSlipReport.ConNameMap.items()
        }
        events: dict[tuple[str, str], set[datetime]] = {}
        current_system = ""

        with report_path.open("r", encoding="utf-8-sig") as stream:
            for raw_line in stream:
                line = raw_line.strip()
                if line.startswith("+++") and line.endswith("+++"):
                    current_system = report_names.get(line[3:-3], "")
                    continue
                if line.startswith("---") and line.endswith("---"):
                    current_system = ""
                    continue
                if current_system not in selected_systems:
                    continue
                # Both formats: date, time, PRN, flag, observation/pair, (elev).
                parts = line.split()
                if len(parts) < 5 or len(parts[0]) != 10:
                    continue
                try:
                    epoch = datetime.fromisoformat(parts[0] + "T" + parts[1])
                    sat_id = CycleSlips._normalize_satellite_id(
                        parts[2].rstrip("*")
                    )
                    flag = int(parts[3])
                except (ValueError, TypeError):
                    continue

                if cutoff_input is not None:
                    elevation = None
                    if len(parts) >= 6:
                        elevation_text = parts[-1]
                        if (
                            elevation_text.startswith("(")
                            and elevation_text.endswith(")")
                            and elevation_text != "(N/A)"
                        ):
                            try:
                                elevation = float(elevation_text[1:-1])
                            except ValueError:
                                elevation = None
                    if elevation is None or elevation < cutoff_input:
                        continue

                if sat_id is not None and flag & 1:
                    # An epoch flagged on multiple phase observations is
                    # plotted once per satellite, not as overlapping markers.
                    events.setdefault((current_system, sat_id), set()).add(epoch)
        return events

    @staticmethod
    def _cycle_plot_segments(
        times: list[datetime],
        values: list[float],
        gap_seconds: float,
    ) -> list[tuple[list[datetime], list[float]]]:
        """Avoid connecting observations through a RINEX data gap."""
        if not times:
            return []
        segments = []
        segment_times = [times[0]]
        segment_values = [values[0]]
        for epoch, value, previous in zip(
            times[1:], values[1:], times[:-1]
        ):
            if (epoch - previous).total_seconds() > gap_seconds:
                segments.append((segment_times, segment_values))
                segment_times, segment_values = [], []
            segment_times.append(epoch)
            segment_values.append(value)
        segments.append((segment_times, segment_values))
        return segments

    def _read_cycle_plot_observations(
        self,
        file_path: Path,
        selected_systems: set[str],
        cutoff_input: int | None = None,
        progress_callback=None,
    ) -> tuple[dict[tuple[str, str], dict], datetime, datetime, float]:
        """Recompute the complete elevation curve at observed RINEX epochs.

        Use the same RINEX parsing, time-valid BeiDou classification and
        indexed broadcast-navigation elevation calculation as CycleSlips.
        """
        lines, start, obs_headers, receiver_xyz = (
            CycleSlips._read_file_and_header(str(file_path), None)
        )
        if not obs_headers:
            raise ValueError("RINEX observation header is missing.")

        # Existing cycle-slip processing puts the day's BRDC file in navdata.
        # Cache other days separately for observation files spanning midnight.
        first_nav, first_glo_nav = CycleSlips._load_navigation_for_cutoff(
            str(file_path), lines, start, None
        )
        first_epoch = CycleSlips._first_normal_epoch(lines, start, None)
        if first_epoch is None:
            raise ValueError("No normal observation epochs were found.")
        first_day = first_epoch.EpochDate.date()
        nav_by_day: dict[object, tuple[dict, dict, dict, dict]] = {
            first_day: (
                first_nav,
                first_glo_nav,
                CycleSlips._build_ephemeris_search_indices(first_nav),
                CycleSlips._build_ephemeris_search_indices(first_glo_nav),
            )
        }
        nav_mapper = OrbFileMapper(str(file_path.parent / "navdata"))

        phase_indices = {
            system: [
                index for index, obs in enumerate(header)
                if obs.split("_", 1)[-1].startswith("L")
            ]
            for system, header in obs_headers.items()
        }
        # The current Cycle Slip ANTEX selection is local to this tab.
        atx_index = atxProcessor.BuildRangeIndex(self.atx_date_ranges)
        series_by_satellite: dict[tuple[str, str], dict] = {}
        first_time = None
        last_time = None
        previous_epoch = None
        intervals: list[float] = []
        index = start
        epochs_read = 0

        while index < len(lines):
            line = lines[index]
            if not line.startswith(">"):
                index += 1
                continue
            special_count = get_special_event_record_count(line)
            if special_count is not None:
                index += special_count + 1
                continue
            epoch_info = RinexUtils.ParseVisibilityEpoch(line)
            if epoch_info is None:
                index += 1
                continue
            epoch = epoch_info.EpochDate
            if first_time is None:
                first_time = epoch
            last_time = epoch
            if previous_epoch is not None:
                elapsed = (epoch - previous_epoch).total_seconds()
                if 0 < elapsed <= 300:
                    intervals.append(elapsed)
            previous_epoch = epoch
            epochs_read += 1
            if progress_callback is not None and epochs_read % 128 == 0:
                progress_callback(epochs_read)

            nav = nav_by_day.get(epoch.date())
            if nav is None:
                nav_path = nav_mapper.GetFileForDate(epoch)
                if not nav_path:
                    raise FileNotFoundError(
                        f"Broadcast navigation is missing for {epoch:%Y-%m-%d}. "
                        "Process this observation file first."
                    )
                eph = RinexNavParser.LoadEphemerides(nav_path)
                glo = RinexNavParser.LoadGlonassEphemerides(nav_path)
                grouped_eph: dict[str, list] = {}
                grouped_glo: dict[str, list] = {}
                for record in eph:
                    grouped_eph.setdefault(record.PRN, []).append(record)
                for record in glo:
                    grouped_glo.setdefault(record.PRN, []).append(record)
                nav = (
                    grouped_eph,
                    grouped_glo,
                    CycleSlips._build_ephemeris_search_indices(grouped_eph),
                    CycleSlips._build_ephemeris_search_indices(grouped_glo),
                )
                nav_by_day[epoch.date()] = nav

            following = min(index + 1 + epoch_info.SatelliteCount, len(lines))
            for sat_line in lines[index + 1:following]:
                if not CycleSlips._valid_satellite_line(sat_line):
                    continue
                raw_system = sat_line[0:1]
                if raw_system == "C":
                    if "C2" not in selected_systems and "C3" not in selected_systems:
                        continue
                elif raw_system not in selected_systems:
                    continue
                sat_id = CycleSlips._normalize_satellite_id(sat_line[:3])
                if sat_id is None:
                    continue
                system, bds_block = (
                    CycleSlips._resolve_constellation_group_and_block(
                        sat_id, epoch, atx_index
                    )
                )
                if system not in selected_systems:
                    continue

                # The horizontal line indicates actual carrier-phase
                # availability, not a fabricated continuous visibility arc.
                available = False
                bounds = observation_bounds(sat_id.encode("ascii"), bds_block)
                for obs_index in phase_indices.get(system, ()):
                    value_start = 3 + 16 * obs_index
                    field = sat_line[value_start:value_start + 14].strip()
                    if not field:
                        continue
                    try:
                        value = float(field.replace(",", "."))
                    except ValueError:
                        continue
                    if math.isfinite(value) and value != 0.0 and (
                        bounds is None or phase_within_bounds(value, bounds[1])
                    ):
                        available = True
                        break
                if not available:
                    continue

                elevation = CycleSlips._satellite_elevation(
                    sat_id, epoch, receiver_xyz,
                    nav[0], nav[1], bds_block,
                    ephemerisSearchByPRN=nav[2],
                    glonassSearchByPRN=nav[3],
                )
                elevation_is_valid = (
                    elevation is not None and math.isfinite(elevation)
                )

                # The processing cutoff must also be respected by the PDF.
                # With no cutoff, preserve the previous plot behavior. With
                # a cutoff, omit every phase/elevation sample whose computed
                # elevation is unavailable or below the selected angle.
                if cutoff_input is not None and (
                    not elevation_is_valid or elevation < cutoff_input
                ):
                    continue

                key = (system, sat_id)
                satellite_series = series_by_satellite.setdefault(
                    key, {"times": [], "elevation_times": [], "elevations": []}
                )
                satellite_series["times"].append(epoch)
                if elevation_is_valid:
                    satellite_series["elevation_times"].append(epoch)
                    satellite_series["elevations"].append(elevation)
            index = following

        if first_time is None or last_time is None:
            raise ValueError("No normal observation epochs were found.")
        intervals.sort()
        nominal_seconds = (
            intervals[(len(intervals) - 1) // 2] if intervals else 30.0
        )
        return (
            series_by_satellite, first_time, last_time,
            max(nominal_seconds * 1.5, 0.1),
        )

    @staticmethod
    def _write_cycle_slip_elevation_pdf(
        pdf_path: Path,
        rinex_name: str,
        report_mode: str,
        series_by_satellite: dict[tuple[str, str], dict],
        event_epochs: dict[tuple[str, str], set[datetime]],
        first_epoch: datetime,
        last_epoch: datetime,
        gap_seconds: float,
        progress_callback=None,
    ) -> None:
        """Group two satellites per A4-landscape page, never mix systems."""
        import matplotlib.dates as mdates
        from matplotlib.backends.backend_pdf import PdfPages
        from matplotlib.figure import Figure
        from matplotlib.ticker import FuncFormatter

        from rinex_diagnosis.plot_time_axis import X_AXIS_LABEL, tick_label

        system_order = ("G", "R", "E", "C2", "C3", "J", "I")
        colors = {
            "G": "#268e5b", "R": "#ec8b28", "E": "#2779b9",
            "C2": "#9054a6", "C3": "#6841a5", "J": "#b08020",
            "I": "#697883",
        }
        system_labels = CycleSlipReport.ConNameMap
        # Same time window for every satellite of this observation file.
        full_day = (
            first_epoch.date() == last_epoch.date()
            and (last_epoch - first_epoch) >= timedelta(hours=8)
        )
        if full_day:
            x_start = datetime.combine(first_epoch.date(), datetime.min.time())
            x_end = x_start + timedelta(days=1)
        else:
            margin = max((last_epoch - first_epoch) / 40, timedelta(minutes=2))
            x_start = first_epoch - margin
            x_end = last_epoch + margin

        with PdfPages(pdf_path) as pdf:
            for system in system_order:
                satellites = sorted(
                    (key for key in series_by_satellite if key[0] == system),
                    key=lambda key: int(key[1][1:]) if key[1][1:].isdigit() else 999,
                )
                for offset in range(0, len(satellites), 2):
                    page_satellites = satellites[offset:offset + 2]
                    figure = Figure(
                        figsize=(11.69, 8.27), constrained_layout=True
                    )
                    axes = figure.subplots(
                        2 * len(page_satellites), 1, sharex=True,
                        gridspec_kw={
                            "height_ratios": [height for _ in page_satellites
                                              for height in (0.7, 1.7)]
                        },
                    )
                    color = colors.get(system, "#357a86")
                    for sat_index, key in enumerate(page_satellites):
                        _, sat_id = key
                        satellite_series = series_by_satellite[key]
                        slip_axis = axes[2 * sat_index]
                        elev_axis = axes[2 * sat_index + 1]
                        times = satellite_series["times"]
                        for segment_times, _ in CycleSlipTab._cycle_plot_segments(
                            times, [0.5] * len(times), gap_seconds
                        ):
                            slip_axis.plot(
                                segment_times, [0.5] * len(segment_times),
                                color=color, linewidth=2.2, solid_capstyle="butt",
                            )
                        slips = sorted(event_epochs.get(key, ()))
                        if slips:
                            slip_axis.vlines(
                                slips, 0.24, 0.76, color="#d32f2f",
                                linewidth=1.8, label="Flagged cycle slip",
                            )
                        slip_axis.set_ylim(0, 1)
                        slip_axis.set_yticks([])
                        slip_axis.set_ylabel(sat_id, fontweight="bold", rotation=0,
                                             labelpad=22, va="center")
                        slip_axis.set_title(
                            f"{sat_id}: phase observations / flagged events "
                            f"({len(slips)} epochs)", fontsize=11, fontweight="bold", pad=3,
                        )
                        slip_axis.text(
                            0.99, 0.88, "Line: observed phase | red: flagged slip",
                            transform=slip_axis.transAxes, ha="right", va="top",
                            fontsize=10, fontweight="bold",
                        )
                        slip_axis.grid(True, axis="x", linestyle="--", alpha=0.45)
                        slip_axis.spines["left"].set_visible(False)
                        slip_axis.spines["right"].set_visible(False)

                        elev_times = satellite_series["elevation_times"]
                        elevations = satellite_series["elevations"]
                        for segment_times, segment_values in (
                            CycleSlipTab._cycle_plot_segments(
                                elev_times, elevations, gap_seconds
                            )
                        ):
                            elev_axis.plot(
                                segment_times, segment_values,
                                color=color, linewidth=1.0,
                            )
                        if not elev_times:
                            elev_axis.text(
                                0.5, 0.5, "Elevation unavailable (check navigation)",
                                ha="center", va="center", transform=elev_axis.transAxes,
                            )
                        elev_axis.set_ylim(
                            -5 if elevations and min(elevations) < 0 else 0, 90
                        )
                        elev_axis.set_ylabel("Elevation (deg)", fontsize=11, fontweight="bold")
                        elev_axis.grid(True, linestyle="--", alpha=0.45)
                        elev_axis.set_xlim(x_start, x_end)
                        if full_day:
                            elev_axis.xaxis.set_major_locator(
                                mdates.HourLocator(interval=2)
                            )
                        else:
                            elev_axis.xaxis.set_major_locator(
                                mdates.AutoDateLocator(minticks=5, maxticks=10)
                            )
                        # Day of year above hh:mm:ss, as in the other modules.
                        elev_axis.xaxis.set_major_formatter(
                            FuncFormatter(
                                lambda value, _position: tick_label(
                                    mdates.num2date(value)
                                )
                            )
                        )
                        elev_axis.tick_params(axis="both", labelsize=11)
                        for label in (elev_axis.get_xticklabels()
                                      + elev_axis.get_yticklabels()):
                            label.set_fontweight("bold")
                    axes[-1].set_xlabel(X_AXIS_LABEL, fontsize=11, fontweight="bold")
                    figure.suptitle(
                        f"{rinex_name} | {system_labels.get(system, system)} "
                        f"| {report_mode} | "
                        f"{offset // 2 + 1}/{(len(satellites) + 1) // 2}",
                        fontsize=12, fontweight="bold",
                    )
                    pdf.savefig(figure)
                    if progress_callback is not None:
                        progress_callback(system, page_satellites[-1][1])

    def _generate_cycle_slip_elevation_plots_parallel(
        self,
        selected_rows: list[int],
        selected_systems: set[str],
        cutoff_input: int | None,
    ) -> None:
        """Produce PDFs in separate per-RINEX processes, keeping Qt in GUI."""
        preferred_suffix = (
            ".turboedit.txt"
            if self.turboedit_radio.isChecked()
            or self.turboedit_loose_radio.isChecked()
            else ".lli.txt"
        )
        jobs: list[tuple[str, str, str, str]] = []
        problems: list[str] = []
        for row in selected_rows:
            if row >= len(gVar.importedFilesPaths):
                continue
            rinex = Path(gVar.importedFilesPaths[row])
            output_dir = rinex.parent / "CycleSlip_Output"
            report = output_dir / rinex.with_suffix(preferred_suffix).name
            if not report.is_file():
                problems.append(
                    f"{rinex.name}: {report.name} not found. "
                    "Process this RINEX in the selected detection mode first."
                )
                continue
            pdf = output_dir / rinex.with_suffix(
                ".cycle_slip_elev_plots.pdf"
            ).name
            jobs.append((str(rinex), str(report), str(pdf),
                         "TurboEdit" if preferred_suffix == ".turboedit.txt"
                         else "LLI"))

        if not jobs:
            QMessageBox.warning(
                self, "Cycle Slip", "No cycle slip-elevation PDF was "
                "created.\n\n" + "\n".join(problems),
            )
            return

        progress = QProgressDialog(self)
        progress.setWindowTitle("Generating Cycle Slip Plots")
        progress.setRange(0, len(jobs))
        progress.setValue(0)
        progress.setCancelButton(None)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.show()
        self.cycle_plot_button.setEnabled(False)
        self.parallel_checkbox.setEnabled(False)
        generated: list[str] = []
        try:
            # Scanning already downloads navigation. Repeat its preparation
            # here to ensure that no download takes place inside workers.
            # A previous canceled scan may have left this event set.
            self._cancel_event.clear()
            progress.setLabelText("Preparing broadcast navigation files...")
            QApplication.processEvents()
            try:
                asyncio.run(
                    self.EnsureNavigationFilesForImportedFilesAsync(
                        [job[0] for job in jobs]
                    )
                )
            except Exception as error:
                problems.append(f"Navigation preparation failed: {error}")
                jobs.clear()

            if jobs:
                context = multiprocessing.get_context("spawn")
                max_workers = min(
                    len(jobs), max(1, (os.cpu_count() or 1) - 1),
                )
                progress.setLabelText(
                    f"Generating PDFs on up to {max_workers} CPU processes..."
                )
                QApplication.processEvents()
                with ProcessPoolExecutor(
                    max_workers=max_workers, mp_context=context,
                ) as executor:
                    # Keep only simple serializable data in the submitted
                    # arguments; no GUI bound methods or Qt objects.
                    futures = {
                        executor.submit(
                            _cycle_elevation_pdf_in_process,
                            rinex, report, pdf, selected_systems,
                            cutoff_input, list(self.atx_date_ranges), mode,
                        ): rinex
                        for rinex, report, pdf, mode in jobs
                    }
                    pending = set(futures)
                    completed = 0
                    while pending:
                        done, pending = wait(
                            pending, timeout=0.1,
                            return_when=FIRST_COMPLETED,
                        )
                        for future in done:
                            name = Path(futures[future]).name
                            try:
                                generated.append(future.result())
                            except Exception as error:
                                problems.append(f"{name}: {error}")
                            completed += 1
                            progress.setLabelText(
                                f"Completed {completed}/{len(jobs)} RINEX PDFs"
                            )
                            progress.setValue(completed)
                        QApplication.processEvents()
        except Exception as error:
            problems.append(f"Parallel PDF processing failed: {error}")
        finally:
            progress.close()
            self.cycle_plot_button.setEnabled(True)
            self.parallel_checkbox.setEnabled(True)

        if generated and not problems:
            QMessageBox.information(
                self, "Cycle Slip", "Cycle slip-elevation PDF plot(s) "
                "created successfully in CycleSlip_Output.",
            )
        elif generated:
            QMessageBox.warning(
                self, "Cycle Slip", "Some PDFs were created, but others "
                "could not be plotted:\n\n" + "\n".join(problems),
            )
        else:
            QMessageBox.warning(
                self, "Cycle Slip", "No cycle slip-elevation PDF was "
                "created.\n\n" + "\n".join(problems),
            )

    def generateCycleSlipElevationPlots_Click(self) -> None:
        if self._cycle_is_processing:
            QMessageBox.information(
                self, "Cycle Slip", "Wait until cycle-slip processing finishes."
            )
            return
        selected_rows = sorted({
            row.row() for row in self.file_table.selectionModel().selectedRows()
        })
        if not selected_rows:
            QMessageBox.information(
                self, "Cycle Slip", "Select at least one processed RINEX file."
            )
            return
        selected_systems = set(self._collect_selected_systems())
        if not selected_systems:
            QMessageBox.warning(
                self, "Cycle Slip", "Select at least one GNSS constellation."
            )
            return
        if {"C2", "C3"} & selected_systems and not self.atx_date_ranges:
            QMessageBox.warning(
                self, "Cycle Slip", "Select a time-valid ANTEX file to plot "
                "BDS-2/BDS-3 elevations."
            )
            return

        cutoff_value = self._read_cutoff()
        if cutoff_value is False:
            return
        cutoff_input = cutoff_value

        paths = [gVar.importedFilesPaths[row] for row in selected_rows
                 if row < len(gVar.importedFilesPaths)]
        if not ensure_imported_observations(self, paths):
            return

        if self.parallel_checkbox.isChecked():
            try:
                self._generate_cycle_slip_elevation_plots_parallel(
                    selected_rows, selected_systems, cutoff_input,
                )
            finally:
                release_imported_observations(self)
            return

        progress = QProgressDialog(self)
        progress.setWindowTitle("Generating Cycle Slip Plots")
        progress.setLabelText("Preparing cycle-slip plot data...")
        progress.setRange(0, 0)
        progress.setCancelButton(None)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.show()
        self.cycle_plot_button.setEnabled(False)
        QApplication.processEvents()
        generated: list[Path] = []
        problems: list[str] = []
        jobs: list[tuple] = []
        try:
            for number, row in enumerate(selected_rows, 1):
                if row >= len(gVar.importedFilesPaths):
                    continue
                file_path = Path(gVar.importedFilesPaths[row])
                progress.setLabelText(
                    f"Reading {file_path.name} ({number}/{len(selected_rows)})..."
                )
                QApplication.processEvents()
                output_dir = file_path.parent / "CycleSlip_Output"
                preferred_suffix = (
                    ".turboedit.txt"
                    if (
                        self.turboedit_radio.isChecked()
                        or self.turboedit_loose_radio.isChecked()
                    )
                    else ".lli.txt"
                )
                report_path = output_dir / file_path.with_suffix(
                    preferred_suffix
                ).name
                if not report_path.is_file():
                    problems.append(
                        f"{file_path.name}: {report_path.name} not found. "
                        "Process this RINEX in the selected detection mode first."
                    )
                    continue
                try:
                    events = self._read_cycle_slip_events(
                        report_path, selected_systems, cutoff_input
                    )

                    def update_read_progress(
                        count: int, current_file=file_path,
                    ) -> None:
                        progress.setLabelText(
                            f"Computing elevation for {current_file.name}: "
                            f"{count:,} epochs..."
                        )
                        QApplication.processEvents()

                    series, first, last, gap = (
                        self._read_cycle_plot_observations(
                            file_path, selected_systems, cutoff_input,
                            progress_callback=update_read_progress,
                        )
                    )

                    if cutoff_input is not None:
                        # Keep flags only at satellite epochs that passed the PDF cutoff.
                        filtered_events: dict[
                            tuple[str, str], set[datetime]
                        ] = {}
                        for key, epochs in events.items():
                            kept = epochs.intersection(series.get(key, {}).get("times", ()))
                            if kept:
                                filtered_events[key] = kept
                        events = filtered_events

                    if not series:
                        problems.append(
                            f"{file_path.name}: no valid phase observations "
                            "for the currently selected GNSS systems."
                        )
                        continue
                    jobs.append((
                        file_path,
                        output_dir / file_path.with_suffix(
                            ".cycle_slip_elev_plots.pdf"
                        ).name,
                        "TurboEdit" if preferred_suffix == ".turboedit.txt" else "LLI",
                        series, events, first, last, gap,
                    ))
                except Exception as error:
                    problems.append(f"{file_path.name}: {error}")

            pages = sum(
                (sum(1 for key in series if key[0] == system) + 1) // 2
                for _, _, _, series, _, _, _, _ in jobs
                for system in ("G", "R", "E", "C2", "C3", "J", "I")
            )
            if pages:
                progress.setRange(0, pages)
                progress.setValue(0)
                completed = 0
                for (file_path, pdf_path, mode, series, events,
                     first, last, gap) in jobs:
                    # Atomic replacement keeps an existing PDF intact if
                    # a later page fails while it is being regenerated.
                    temporary = pdf_path.with_suffix(".pdf.tmp")

                    def update_page(
                        system: str, satellite: str, current_file=file_path,
                    ) -> None:
                        nonlocal completed
                        completed += 1
                        progress.setLabelText(
                            f"Generating {current_file.name}: {system} {satellite} "
                            f"({completed}/{pages})"
                        )
                        progress.setValue(completed)
                        QApplication.processEvents()

                    try:
                        self._write_cycle_slip_elevation_pdf(
                            temporary, file_path.name, mode, series, events,
                            first, last, gap, progress_callback=update_page,
                        )
                        temporary.replace(pdf_path)
                        generated.append(pdf_path)
                    except Exception as error:
                        temporary.unlink(missing_ok=True)
                        problems.append(f"{file_path.name}: {error}")
        finally:
            progress.close()
            self.cycle_plot_button.setEnabled(True)
            release_imported_observations(self)

        if generated and not problems:
            QMessageBox.information(
                self, "Cycle Slip", "Cycle slip-elevation PDF plot(s) "
                "created successfully in CycleSlip_Output."
            )
        elif generated:
            QMessageBox.warning(
                self, "Cycle Slip", "Some PDFs were created, but others "
                "could not be plotted:\n\n" + "\n".join(problems)
            )
        else:
            QMessageBox.warning(
                self, "Cycle Slip", "No cycle slip-elevation PDF was "
                "created.\n\n" + "\n".join(problems)
            )
