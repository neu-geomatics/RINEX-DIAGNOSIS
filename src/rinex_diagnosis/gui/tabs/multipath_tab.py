from datetime import datetime
from pathlib import Path
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
import multiprocessing
import os
import re
import tempfile


from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QProgressDialog,
    QVBoxLayout,
    QWidget,
)

from rinex_diagnosis.CycleSlips import CycleSlips
from rinex_diagnosis.FrequencyData import FrequencyData
from rinex_diagnosis.gVar import gVar
from rinex_diagnosis.gui.tabs.multipath_workflow import (
    MultipathWorkflowMixin,
)
from rinex_diagnosis.gui.widgets.file_table import FileTable
from rinex_diagnosis.gui.widgets.gnss_selector import GnssSelector
from rinex_diagnosis.InputDialogForm import InputDialogForm


def _generate_multipath_pdf_in_process(
    file_path: str,
    allowed_systems: set[str],
) -> tuple[str, str]:
    """Read the existing reports and write one RINEX PDF in a spawned worker."""
    rinex_path = Path(file_path)
    output_dir = rinex_path.parent / "Multipath_Output"
    epoch_path = output_dir / rinex_path.with_suffix(
        ".epoch_wise_multipath.txt"
    ).name
    summary_path = output_dir / rinex_path.with_suffix(
        ".summary_multipath.txt"
    ).name
    if not epoch_path.is_file() or not summary_path.is_file():
        raise FileNotFoundError(
            "Multipath output files were not found. Process this RINEX first."
        )

    series = MultipathTab._read_multipath_epoch_series(
        epoch_path, allowed_systems,
    )
    if not series:
        raise ValueError(
            "No epoch-wise data were found for the selected GNSS systems."
        )
    if not any(
        data["mp1_times"] or data["mp2_times"]
        for data in series.values()
    ):
        raise ValueError("No MP1/MP2 pages could be generated.")

    rms_values = MultipathTab._read_multipath_summary_rms(summary_path)
    pdf_path = output_dir / rinex_path.with_suffix(
        ".multipath_elev_plots.pdf"
    ).name
    # Keep an existing PDF intact if a spawned worker fails while writing.
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=".multipath_plot_", suffix=".pdf",
            dir=output_dir, delete=False,
        ) as handle:
            temp_path = Path(handle.name)
        MultipathTab._write_multipath_elevation_pdf(
            temp_path, rinex_path.name, series, rms_values,
            time_span=MultipathTab._read_multipath_rinex_span(epoch_path),
        )
        os.replace(temp_path, pdf_path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return file_path, str(pdf_path)


class MultipathTab(MultipathWorkflowMixin, QWidget):
    """Multipath module GUI.

    The layout intentionally follows the Cycle Slip module while omitting
    the Cycle Slip-specific Options radio-button group. Processing logic is
    kept separate so this change only introduces the Multipath GUI controls.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        # Keep the Multipath ANTEX selection independent from the other
        # processing tabs, matching the module-local behavior of Cycle Slip.
        self.atx_source_path: str | None = None
        self.atx_formatted_path: str | None = None
        self.atx_date_ranges: list = []

        root_layout = QHBoxLayout(self)

        left_panel = QWidget()
        left_panel.setFixedWidth(205)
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

        # Cycle Slip's "Options" radio-button group is intentionally not
        # included in the Multipath module.

        frequency_group = QGroupBox("Frequency Config")
        frequency_layout = QVBoxLayout(frequency_group)

        self.frequency_config_button = QPushButton(
            "Frequency Config File"
        )

        default_config = (
            Path(gVar.UserConfigFolder)
            / "default.config"
        )
        self.lastSelectedConfigFile = str(default_config)
        self.frequency_file_label = QLabel(
            default_config.name
            if default_config.is_file()
            else "Frequency File"
        )

        frequency_layout.addWidget(
            self.frequency_config_button
        )
        frequency_layout.addWidget(
            self.frequency_file_label
        )
        left_layout.addWidget(frequency_group)

        cutoff_row = QHBoxLayout()

        self.cutoff_label = QLabel("Cut-Off")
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
            "Process independent RINEX files in separate CPU processes "
            "(reserving one logical CPU when possible)."
        )
        left_layout.addWidget(self.parallel_checkbox)

        process_buttons = QHBoxLayout()

        self.start_button = QPushButton("START\nPROCESS")
        self.start_button.setMinimumHeight(44)

        self.terminate_button = QPushButton(
            "Terminate\nProcess"
        )
        self.terminate_button.setMinimumHeight(44)
        self.terminate_button.setEnabled(False)

        process_buttons.addWidget(self.start_button)
        process_buttons.addWidget(self.terminate_button)
        left_layout.addLayout(process_buttons)

        self.multipath_plot_button = QPushButton(
            "Generate multipath-elev\nplots of the selected RINEX"
        )
        self.multipath_plot_button.setMinimumHeight(54)
        left_layout.addWidget(self.multipath_plot_button)
        left_layout.addStretch()

        self.file_table = FileTable(
            ["File Name", "Start Epoch", "Status", "Progress"]
        )
        self.file_table.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
        )
        table_header = self.file_table.horizontalHeader()
        table_header.setStretchLastSection(False)
        table_header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.file_table.setColumnWidth(3, 80)

        root_layout.addWidget(left_panel)
        root_layout.addWidget(self.file_table, 1)

        # Use exactly the same Frequency Config dialog as Cycle Slip.
        self.frequency_config_button.clicked.connect(
            self.button9_Click
        )

        self._initialize_multipath_workflow()
        self.multipath_plot_button.clicked.connect(
            self.generateMultipathElevationPlots_Click
        )

    @staticmethod
    def _get_system_code(systemName: str) -> str:
        systemCodes = {
            "GPS": "G",
            "GLONASS": "R",
            "GALILEO": "E",
            "BEIDOU-2": "C2",
            "BEIDOU-3": "C3",
            "QZSS": "J",
            "IRNSS": "I",
        }
        return systemCodes.get(systemName, "")

    def button9_Click(self) -> None:
        """Open Cycle Slip's Frequency Config dialog for Multipath.

        Multipath uses the same dual-frequency TurboEdit-style input rules:
        each selected constellation must contain two code observations and
        their two matching carrier-phase observations on different bands.
        Semicolon-delimited alternatives are accepted in the same way as in
        Cycle Slip.
        """
        if self._is_processing:
            return

        inputDialog = InputDialogForm(self)
        inputDialog.SelectedFilePathToLoad = (
            self.lastSelectedConfigFile
        )

        result = inputDialog.exec()
        if result != QDialog.DialogCode.Accepted:
            return

        selectedFile = inputDialog.SelectedConfigFilePath
        if selectedFile is None:
            return

        updatedFreqs = inputDialog.GetFrequencies()
        selectedSystems = [
            self._get_system_code(systemName)
            for systemName in self.gnss_selector.selected_systems()
        ]
        selectedSystems = [
            system for system in selectedSystems if system
        ]

        # Reuse the Cycle Slip validator instead of duplicating its rules.
        _, errors = CycleSlips.ValidateTurboEditConfiguration(
            updatedFreqs,
            selectedSystems,
        )
        if errors:
            QMessageBox.warning(
                self,
                "Invalid Multipath Frequency Configuration",
                "\n".join(errors),
            )
            return

        self.SaveFrequenciesToFile(
            selectedFile,
            updatedFreqs,
        )
        FrequencyData.SetFrequencies(updatedFreqs)

        self.lastSelectedConfigFile = selectedFile
        self.frequency_file_label.setText(
            Path(selectedFile).name
        )

    def SaveFrequenciesToFile(
        self,
        filePath: str,
        freqMap: dict[str, list[str]],
    ) -> None:
        """Save a Frequency Config file exactly as Cycle Slip does."""
        with open(
            filePath,
            "r",
            encoding="utf-8-sig",
        ) as file:
            lines = file.read().splitlines()

        updatedLines: list[str] = []
        freqCopy = dict(freqMap)

        for line in lines:
            trimmed = line.strip()

            if not trimmed or trimmed.startswith("#"):
                updatedLines.append(line)
                continue

            parts = trimmed.split(":")
            if len(parts) < 2:
                updatedLines.append(line)
                continue

            constellation = parts[0]
            if constellation in freqCopy:
                updatedLines.append(
                    constellation
                    + ":"
                    + " ".join(freqCopy[constellation])
                )
                del freqCopy[constellation]
            else:
                updatedLines.append(line)

        for constellation, frequencies in freqCopy.items():
            updatedLines.append(
                constellation
                + ":"
                + " ".join(frequencies)
            )

        with open(
            filePath,
            "w",
            encoding="utf-8",
            newline="\n",
        ) as file:
            for line in updatedLines:
                file.write(line + "\n")

    def SetAtxSelection(
        self,
        sourcePath: str | None,
        formattedPath: str | None,
        dateRanges: list,
    ) -> None:
        """Set ANTEX data used only by the Multipath module."""
        self.atx_source_path = sourcePath
        self.atx_formatted_path = formattedPath
        self.atx_date_ranges = list(dateRanges or [])

        displayPath = sourcePath or formattedPath or ""
        self.atx_file.setText(
            Path(displayPath).name if displayPath else ""
        )
        self.atx_file.setToolTip(displayPath)

    @staticmethod
    def _multipath_report_system_codes(selected_systems: list[str]) -> set[str]:
        report_codes = {
            "G": "G",
            "R": "R",
            "E": "E",
            "C2": "C2",
            "C3": "C3",
            "J": "Q",
            "I": "I",
        }
        return {
            report_codes[system]
            for system in selected_systems
            if system in report_codes
        }

    @staticmethod
    def _read_multipath_summary_rms(
        summary_path: Path,
    ) -> dict[tuple[str, str, int], float]:
        """Read MP1/MP2 RMS values from the existing summary report.

        Returned RMS values remain in the report unit (centimetres).  The
        plotting routine converts them to metres together with the epoch-wise
        MP values so the PDF uses the same unit as the requested example.
        """
        rms_values: dict[tuple[str, str, int], float] = {}
        current_system = ""
        section_re = re.compile(r"^\+\+\+(.+?)\+\+\+$")
        rms_re = re.compile(
            r"^MP([12])_([^\s_]+)_RMSE\s+"
            r"([-+]?\d+(?:\.\d+)?(?:[Ee][-+]?\d+)?)$"
        )

        with summary_path.open("r", encoding="utf-8-sig") as stream:
            for raw_line in stream:
                line = raw_line.strip()
                section_match = section_re.match(line)
                if section_match:
                    current_system = section_match.group(1)
                    continue
                if line.startswith("---"):
                    current_system = ""
                    continue

                match = rms_re.match(line)
                if match is None or not current_system:
                    continue
                mp_index = int(match.group(1))
                satellite = match.group(2)
                rms_values[(current_system, satellite, mp_index)] = float(
                    match.group(3)
                )

        return rms_values

    @staticmethod
    def _read_multipath_epoch_series(
        epoch_path: Path,
        allowed_systems: set[str],
    ) -> dict[
        tuple[str, str],
        dict[str, list],
    ]:
        """Read MP1, MP2 and elevation series from an epoch-wise report."""
        by_satellite: dict[tuple[str, str], dict[str, list]] = {}
        current_system = ""
        section_re = re.compile(r"^\+\+\+(.+?)\+\+\+$")
        value_re = re.compile(
            r"^MP([12])_([^\s_]+)\s+"
            r"(\d{4}-\d{2}-\d{2})\s+"
            r"(\d{2}:\d{2}:\d{2}(?:\.\d+)?)\s+"
            r"([-+]?\d+(?:\.\d+)?(?:[Ee][-+]?\d+)?)\s+"
            r"\((N/A|[-+]?\d+(?:\.\d+)?(?:[Ee][-+]?\d+)?)\)$"
        )

        with epoch_path.open("r", encoding="utf-8-sig") as stream:
            for raw_line in stream:
                line = raw_line.strip()
                section_match = section_re.match(line)
                if section_match:
                    current_system = section_match.group(1)
                    continue
                if line.startswith("---"):
                    current_system = ""
                    continue
                if not current_system or current_system not in allowed_systems:
                    continue

                match = value_re.match(line)
                if match is None:
                    continue

                mp_index = int(match.group(1))
                satellite = match.group(2)
                epoch = datetime.fromisoformat(
                    match.group(3) + " " + match.group(4)
                )
                mp_metres = float(match.group(5)) / 100.0
                elevation_text = match.group(6)
                elevation = (
                    None
                    if elevation_text == "N/A"
                    else float(elevation_text)
                )

                series = by_satellite.setdefault(
                    (current_system, satellite),
                    {
                        "mp1_times": [],
                        "mp1_values": [],
                        "mp2_times": [],
                        "mp2_values": [],
                        "elevation_times": [],
                        "elevations": [],
                    },
                )
                series[f"mp{mp_index}_times"].append(epoch)
                series[f"mp{mp_index}_values"].append(mp_metres)

                # MP1 and MP2 reports carry the same elevation for the same
                # epoch.  Keep one copy, from MP1, for the bottom panel.
                if mp_index == 1 and elevation is not None:
                    series["elevation_times"].append(epoch)
                    series["elevations"].append(elevation)

        return by_satellite

    @staticmethod
    def _multipath_plot_segments(
        times: list[datetime],
        values: list[float],
    ) -> list[tuple[list[datetime], list[float]]]:
        """Split a plot series at data gaps so arcs are not joined by lines."""
        if not times or not values:
            return []
        if len(times) == 1:
            return [(times, values)]

        intervals = sorted(
            (times[index] - times[index - 1]).total_seconds()
            for index in range(1, len(times))
            if times[index] > times[index - 1]
        )
        nominal = intervals[(len(intervals) - 1) // 2] if intervals else 0.0
        gap_limit = nominal * 1.5 if nominal > 0.0 else float("inf")

        segments: list[tuple[list[datetime], list[float]]] = []
        segment_times = [times[0]]
        segment_values = [values[0]]
        for index in range(1, min(len(times), len(values))):
            elapsed = (times[index] - times[index - 1]).total_seconds()
            if elapsed > gap_limit:
                segments.append((segment_times, segment_values))
                segment_times = []
                segment_values = []
            segment_times.append(times[index])
            segment_values.append(values[index])

        if segment_times:
            segments.append((segment_times, segment_values))
        return segments

    @staticmethod
    def _multipath_satellite_sort_key(
        item: tuple[str, str],
    ) -> tuple[int, str, int]:
        system_order = {
            "G": 0,
            "R": 1,
            "E": 2,
            "C2": 3,
            "C3": 4,
            "Q": 5,
            "I": 6,
        }
        system, satellite = item
        digits = "".join(character for character in satellite if character.isdigit())
        prn = int(digits) if digits else 999
        return system_order.get(system, 99), satellite[:1], prn

    @staticmethod
    def _read_multipath_rinex_span(
        epoch_path: Path,
    ) -> tuple[datetime, datetime] | None:
        """RINEX first/last epoch from the epoch-wise report header.

        Reports written before this header existed return None.
        """
        start = end = None
        with epoch_path.open("r", encoding="utf-8-sig") as stream:
            for raw_line in stream:
                line = raw_line.strip()
                if line.startswith("+++"):
                    break
                try:
                    if line.startswith("RINEX start:"):
                        start = datetime.fromisoformat(line.split(":", 1)[1].strip())
                    elif line.startswith("RINEX end:"):
                        end = datetime.fromisoformat(line.split(":", 1)[1].strip())
                except ValueError:
                    return None
        if start is None or end is None:
            return None
        return start, end

    @staticmethod
    def _write_multipath_elevation_pdf(
        output_path: Path,
        rinex_name: str,
        series_by_satellite: dict[tuple[str, str], dict[str, list]],
        rms_values: dict[tuple[str, str, int], float],
        progress_callback=None,
        time_span: tuple[datetime, datetime] | None = None,
    ) -> None:
        """``time_span`` is the RINEX (first, last) epoch for every page.

        Without it (reports from older versions) the first and last epoch of
        all plotted satellites is used, so every page still shares one axis.
        """
        import math

        from matplotlib.backends.backend_pdf import PdfPages
        from matplotlib.figure import Figure

        from rinex_diagnosis.plot_time_axis import X_AXIS_LABEL, rinex_time_axis

        if time_span is None:
            all_times = [
                epoch
                for series in series_by_satellite.values()
                for name in ("mp1_times", "mp2_times", "elevation_times")
                for epoch in series[name]
            ]
            if all_times:
                time_span = (min(all_times), max(all_times))
        time_axis = rinex_time_axis(*time_span) if time_span else None

        with PdfPages(output_path) as pdf:
            for system_satellite in sorted(
                series_by_satellite,
                key=MultipathTab._multipath_satellite_sort_key,
            ):
                system, satellite = system_satellite
                series = series_by_satellite[system_satellite]
                if not series["mp1_times"] and not series["mp2_times"]:
                    continue

                figure = Figure(figsize=(11.69, 8.27), constrained_layout=True)
                axes = figure.subplots(3, 1, sharex=True)
                mp1_axis, mp2_axis, elevation_axis = axes

                for segment_times, segment_values in (
                    MultipathTab._multipath_plot_segments(
                        series["mp1_times"], series["mp1_values"]
                    )
                ):
                    mp1_axis.plot(segment_times, segment_values, linewidth=0.8)
                for segment_times, segment_values in (
                    MultipathTab._multipath_plot_segments(
                        series["mp2_times"], series["mp2_values"]
                    )
                ):
                    mp2_axis.plot(segment_times, segment_values, linewidth=0.8)
                for segment_times, segment_values in (
                    MultipathTab._multipath_plot_segments(
                        series["elevation_times"], series["elevations"]
                    )
                ):
                    elevation_axis.plot(
                        segment_times,
                        segment_values,
                        linewidth=0.9,
                    )

                mp1_axis.set_title(f"MP1_{satellite}", fontweight="bold")
                mp2_axis.set_title(f"MP2_{satellite}", fontweight="bold")
                elevation_axis.set_title(
                    f"Elevation_{satellite}", fontweight="bold"
                )
                mp1_axis.set_ylabel("Multipath (m)")
                mp2_axis.set_ylabel("Multipath (m)")
                elevation_axis.set_ylabel("Elevation (deg)")
                elevation_axis.set_xlabel(X_AXIS_LABEL)
                # Fixed 0-90 deg scale; satellites tracked slightly below the
                # horizon extend it down to the next multiple of 5 deg.
                lowest_elevation = min(series["elevations"], default=0.0)
                elevation_axis.set_ylim(
                    0.0 if lowest_elevation >= 0.0
                    else 5.0 * math.floor(lowest_elevation / 5.0),
                    90.0,
                )

                # Keep MP1 and MP2 on exactly the same symmetric vertical
                # scale for this satellite.  The larger absolute MP value
                # from either series defines the common limit.
                all_mp_values = series["mp1_values"] + series["mp2_values"]
                if all_mp_values:
                    common_limit = max(abs(value) for value in all_mp_values)
                    if common_limit <= 0.0:
                        common_limit = 1.0e-6
                    else:
                        common_limit *= 1.05
                    mp1_axis.set_ylim(-common_limit, common_limit)
                    mp2_axis.set_ylim(-common_limit, common_limit)

                for axis in axes:
                    axis.grid(True, linestyle="--", linewidth=0.5, alpha=0.6)

                rms_mp1_cm = rms_values.get((system, satellite, 1))
                if rms_mp1_cm is not None:
                    mp1_axis.text(
                        0.995,
                        0.95,
                        f"RMSE = {rms_mp1_cm / 100.0:.3f} m",
                        transform=mp1_axis.transAxes,
                        ha="right",
                        va="top",
                    )
                rms_mp2_cm = rms_values.get((system, satellite, 2))
                if rms_mp2_cm is not None:
                    mp2_axis.text(
                        0.995,
                        0.95,
                        f"RMSE = {rms_mp2_cm / 100.0:.3f} m",
                        transform=mp2_axis.transAxes,
                        ha="right",
                        va="top",
                    )

                # X axis spans the RINEX start/end with day of year above
                # hh:mm:ss; sharex=True carries it to the MP1/MP2 panels.
                title = f"{rinex_name} - {satellite}"
                if time_axis is not None:
                    time_axis.apply(elevation_axis)
                    title += "\n" + time_axis.span_text

                figure.suptitle(title, fontweight="bold")
                pdf.savefig(figure)
                if progress_callback is not None:
                    progress_callback(system, satellite)

    def generateMultipathElevationPlots_Click(self) -> None:
        if self._is_processing:
            QMessageBox.information(
                self,
                "Multipath",
                "Wait until the current Multipath processing is finished.",
            )
            return

        selected_rows = sorted(
            {index.row() for index in self.file_table.selectionModel().selectedRows()}
        )
        if not selected_rows:
            QMessageBox.information(
                self,
                "Multipath",
                "Select at least one processed RINEX file in the list.",
            )
            return

        selected_systems = self._collect_multipath_systems()
        allowed_systems = self._multipath_report_system_codes(selected_systems)
        if not allowed_systems:
            QMessageBox.warning(
                self,
                "Multipath",
                "Select at least one GNSS constellation for plotting.",
            )
            return

        if self.parallel_checkbox.isChecked():
            self._generate_multipath_plots_parallel(
                selected_rows, allowed_systems,
            )
            return

        generated_paths: list[Path] = []
        problems: list[str] = []
        plot_jobs: list[tuple[Path, Path, dict, dict, tuple | None]] = []

        progress = QProgressDialog(self)
        progress.setLabelText("Preparing Multipath plot data...")
        progress.setRange(0, 0)
        progress.setCancelButton(None)
        progress.setWindowTitle("Generating Multipath Plots")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.show()
        QApplication.processEvents()

        try:
            # First read the requested report files.  The progress dialog is
            # indeterminate during this short preparation stage because the
            # number of satellite pages is not known until the reports have
            # been parsed.
            for file_number, row in enumerate(selected_rows, start=1):
                if row < 0 or row >= len(gVar.importedFilesPaths):
                    continue
                file_path = Path(gVar.importedFilesPaths[row])
                progress.setLabelText(
                    f"Reading {file_path.name} "
                    f"({file_number}/{len(selected_rows)})..."
                )
                QApplication.processEvents()

                output_dir = file_path.parent / "Multipath_Output"
                epoch_path = output_dir / file_path.with_suffix(
                    ".epoch_wise_multipath.txt"
                ).name
                summary_path = output_dir / file_path.with_suffix(
                    ".summary_multipath.txt"
                ).name

                if not epoch_path.is_file() or not summary_path.is_file():
                    problems.append(
                        file_path.name
                        + ": Multipath output files were not found. "
                        + "Process this RINEX first."
                    )
                    continue

                try:
                    series = self._read_multipath_epoch_series(
                        epoch_path,
                        allowed_systems,
                    )
                    if not series:
                        problems.append(
                            file_path.name
                            + ": no epoch-wise data were found for the "
                            + "currently selected GNSS systems."
                        )
                        continue
                    rms_values = self._read_multipath_summary_rms(summary_path)
                    pdf_path = output_dir / file_path.with_suffix(
                        ".multipath_elev_plots.pdf"
                    ).name
                    time_span = self._read_multipath_rinex_span(epoch_path)
                    plot_jobs.append(
                        (file_path, pdf_path, series, rms_values, time_span)
                    )
                except Exception as ex:
                    problems.append(file_path.name + ": " + str(ex))

            total_pages = sum(
                1
                for _, _, series, _, _ in plot_jobs
                for satellite_series in series.values()
                if satellite_series["mp1_times"] or satellite_series["mp2_times"]
            )

            if total_pages > 0:
                progress.setRange(0, total_pages)
                progress.setValue(0)
                completed_pages = 0

                for file_path, pdf_path, series, rms_values, time_span in plot_jobs:
                    def update_progress(
                        _system: str,
                        satellite: str,
                        current_file=file_path,
                    ) -> None:
                        nonlocal completed_pages
                        completed_pages += 1
                        progress.setLabelText(
                            f"Generating {current_file.name}: {satellite} "
                            f"({completed_pages}/{total_pages})"
                        )
                        progress.setValue(completed_pages)
                        QApplication.processEvents()

                    try:
                        self._write_multipath_elevation_pdf(
                            pdf_path,
                            file_path.name,
                            series,
                            rms_values,
                            progress_callback=update_progress,
                            time_span=time_span,
                        )
                        generated_paths.append(pdf_path)
                    except Exception as ex:
                        problems.append(file_path.name + ": " + str(ex))
            QApplication.processEvents()
        finally:
            progress.close()

        if generated_paths and not problems:
            QMessageBox.information(
                self,
                "Multipath",
                "Multipath-elevation PDF plot(s) created successfully.",
            )
        elif generated_paths:
            QMessageBox.warning(
                self,
                "Multipath",
                "Some PDFs were created, but some files could not be plotted:\n\n"
                + "\n".join(problems),
            )
        else:
            QMessageBox.warning(
                self,
                "Multipath",
                "No Multipath-elevation PDF was created.\n\n"
                + "\n".join(problems),
            )

    def _generate_multipath_plots_parallel(
        self,
        selected_rows: list[int],
        allowed_systems: set[str],
    ) -> None:
        """Generate PDF reports concurrently, one RINEX file per process."""
        file_paths = [
            gVar.importedFilesPaths[row]
            for row in selected_rows
            if 0 <= row < len(gVar.importedFilesPaths)
        ]
        if not file_paths:
            return
        context = multiprocessing.get_context("spawn")
        max_workers = min(
            len(file_paths), max(1, (os.cpu_count() or 1) - 1),
        )
        generated_paths: list[Path] = []
        problems: list[str] = []
        progress = QProgressDialog(self)
        progress.setWindowTitle("Generating Multipath Plots")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setCancelButton(None)
        progress.setRange(0, len(file_paths))
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.setLabelText("Generating Multipath PDFs in parallel...")
        progress.show()
        QApplication.processEvents()
        try:
            with ProcessPoolExecutor(
                max_workers=max_workers, mp_context=context,
            ) as executor:
                futures = {
                    executor.submit(
                        _generate_multipath_pdf_in_process,
                        file_path, allowed_systems,
                    ): file_path
                    for file_path in file_paths
                }
                pending = set(futures)
                completed = 0
                while pending:
                    done, pending = wait(
                        pending, timeout=0.15,
                        return_when=FIRST_COMPLETED,
                    )
                    for future in done:
                        file_path = futures[future]
                        completed += 1
                        try:
                            _, pdf_path = future.result()
                            generated_paths.append(Path(pdf_path))
                        except Exception as ex:
                            problems.append(Path(file_path).name + ": " + str(ex))
                        progress.setValue(completed)
                        progress.setLabelText(
                            f"Completed {completed}/{len(file_paths)} "
                            "Multipath PDF jobs..."
                        )
                    QApplication.processEvents()
        except Exception as ex:
            problems.append("Unable to complete parallel plotting: " + str(ex))
        finally:
            progress.close()

        if generated_paths and not problems:
            QMessageBox.information(
                self, "Multipath",
                "Multipath-elevation PDF plot(s) created successfully.",
            )
        elif generated_paths:
            QMessageBox.warning(
                self, "Multipath",
                "Some PDFs were created, but some files could not be plotted:\n\n"
                + "\n".join(problems),
            )
        else:
            QMessageBox.warning(
                self, "Multipath",
                "No Multipath-elevation PDF was created.\n\n"
                + "\n".join(problems),
            )
