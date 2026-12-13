"""RINEX Filter tab: input selection and filtering controls."""

from __future__ import annotations

import asyncio
import multiprocessing
import os
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from pathlib import Path
from threading import Event

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from rinex_diagnosis.atxProcessor import DateRange, atxProcessor
from rinex_diagnosis.BasicHandler import ProcessingCanceled
from rinex_diagnosis.process_cancel import ProcessStopFlag
from rinex_diagnosis.gui.observation_import import (
    OBSERVATION_FILE_FILTER,
    ensure_imported_observations,
    prepare_imported_observations,
    release_imported_observations,
)
from rinex_diagnosis.gui.tabs.epoch_availability_cutoff import (
    ensure_epoch_availability_navigation_files,
)
from rinex_diagnosis.gui.tabs.rinex_filter_multiprocessing import (
    initialize_filter_worker,
    process_filter_task,
)
from rinex_diagnosis.gui.tabs.rinex_filter import (
    RinexFilterCancelled,
    RinexFilterError,
    RinexFilterOptions,
    RinexFilterResult,
    build_filter_options,
    filter_rinex_file,
    has_usable_approx_position,
)
from rinex_diagnosis.gui.widgets.file_table import FileTable
from rinex_diagnosis.gui.widgets.gnss_selector import GnssSelector
from rinex_diagnosis.zUtil import zUtil


class _RinexFilterWorker(QThread):
    """Prepare BRDC data and filter imported RINEX files off the GUI thread."""

    file_started = Signal(int)
    file_progress = Signal(int, int)
    file_processed = Signal(int, object)
    file_failed = Signal(int, str)
    navigation_warning = Signal(str)

    def __init__(
        self,
        paths: list[str],
        options: RinexFilterOptions,
        atx_date_ranges: list[DateRange],
        parent: QWidget,
    ) -> None:
        super().__init__(parent)
        self.paths = tuple(paths)
        self.options = options
        self.atx_date_ranges = list(atx_date_ranges or [])
        self.cancel = Event()

    def run(self) -> None:
        if self.options.cutoff_enabled:
            navigation_paths = [
                path
                for path in self.paths
                if has_usable_approx_position(path)
            ]
            try:
                navigation_result = asyncio.run(
                    ensure_epoch_availability_navigation_files(
                        navigation_paths,
                        self.cancel,
                    )
                )
            except ProcessingCanceled:
                return
            except (OSError, RuntimeError, ValueError) as exc:
                self.navigation_warning.emit(
                    "Unable to prepare broadcast navigation files:\n" + str(exc)
                )
            else:
                if navigation_result.FailedDownloads:
                    details = []
                    for result in navigation_result.FailedDownloads[:5]:
                        name = getattr(result, "FileName", "navigation file")
                        error = getattr(result, "ErrorMessage", "download failed")
                        details.append(f"{name}: {error}")
                    if len(navigation_result.FailedDownloads) > 5:
                        details.append(
                            f"... and {len(navigation_result.FailedDownloads) - 5} more"
                        )
                    self.navigation_warning.emit(
                        "Some broadcast navigation files could not be downloaded.\n\n"
                        + "\n".join(details)
                    )

        for index, filename in enumerate(self.paths):
            if self.cancel.is_set():
                break

            self.file_started.emit(index)
            try:
                result = filter_rinex_file(
                    filename,
                    self.options,
                    self.atx_date_ranges,
                    self.cancel,
                    progress=lambda percent, row=index: self.file_progress.emit(row, percent),
                )
            except RinexFilterCancelled:
                break
            except (RinexFilterError, OSError, ValueError) as exc:
                self.file_failed.emit(index, str(exc))
            else:
                self.file_processed.emit(index, result)


class _RinexFilterParallelWorker(QThread):
    """Prepare navigation, then filter independent RINEX files in spawned processes."""

    file_started = Signal(int)
    file_progress = Signal(int, int)
    file_processed = Signal(int, object)
    file_failed = Signal(int, str)
    navigation_warning = Signal(str)

    def __init__(
        self,
        paths: list[str],
        options: RinexFilterOptions,
        atx_date_ranges: list[DateRange],
        parent: QWidget,
    ) -> None:
        super().__init__(parent)
        self.paths = tuple(paths)
        self.options = options
        self.atx_date_ranges = list(atx_date_ranges or [])
        self.cancel = Event()
        self._process_cancel = None

    def request_cancel(self) -> None:
        self.cancel.set()
        if self._process_cancel is not None:
            self._process_cancel.set()

    def _prepare_navigation(self) -> bool:
        # Download BRDC files before creating the process pool. Keep the
        # existing sequential worker's best-effort download/error behavior.
        if self.options.cutoff_enabled:
            navigation_paths = [
                path for path in self.paths
                if has_usable_approx_position(path)
            ]
            if self.cancel.is_set():
                return False
            try:
                navigation_result = asyncio.run(
                    ensure_epoch_availability_navigation_files(
                        navigation_paths, self.cancel,
                    )
                )
            except ProcessingCanceled:
                return False
            except (OSError, RuntimeError, ValueError) as exc:
                self.navigation_warning.emit(
                    "Unable to prepare broadcast navigation files:\n" + str(exc)
                )
            else:
                if navigation_result.FailedDownloads:
                    details = []
                    for result in navigation_result.FailedDownloads[:5]:
                        name = getattr(result, "FileName", "navigation file")
                        error = getattr(result, "ErrorMessage", "download failed")
                        details.append(f"{name}: {error}")
                    if len(navigation_result.FailedDownloads) > 5:
                        details.append(
                            f"... and {len(navigation_result.FailedDownloads) - 5} more"
                        )
                    self.navigation_warning.emit(
                        "Some broadcast navigation files could not be downloaded.\n\n"
                        + "\n".join(details)
                    )
        return not self.cancel.is_set()

    def run(self) -> None:
        if not self.paths or not self._prepare_navigation():
            return

        context = multiprocessing.get_context("spawn")
        workers = min(len(self.paths), max(1, (os.cpu_count() or 1) - 1))
        process_cancel = ProcessStopFlag(context)
        self._process_cancel = process_cancel
        if self.cancel.is_set():
            process_cancel.set()
            self._process_cancel = None
            return

        # Children write each file's percentage into a shared integer array.
        progress = context.RawArray("i", len(self.paths))
        shown = [0] * len(self.paths)
        pending = {}
        try:
            with ProcessPoolExecutor(
                max_workers=workers,
                mp_context=context,
                initializer=initialize_filter_worker,
                initargs=(self.options, self.atx_date_ranges, process_cancel, progress),
            ) as executor:
                for index, filename in enumerate(self.paths):
                    if self.cancel.is_set():
                        break
                    future = executor.submit(process_filter_task, index, filename)
                    pending[future] = index
                    self.file_started.emit(index)

                while pending:
                    if self.cancel.is_set():
                        process_cancel.set()
                        for future in pending:
                            future.cancel()
                    done, _ = wait(
                        pending, timeout=0.15, return_when=FIRST_COMPLETED,
                    )
                    for index in pending.values():
                        if progress[index] != shown[index]:
                            shown[index] = progress[index]
                            self.file_progress.emit(index, shown[index])
                    for future in done:
                        index = pending.pop(future)
                        if future.cancelled():
                            continue
                        try:
                            row, status, payload = future.result()
                        except Exception as exc:
                            if not self.cancel.is_set():
                                self.file_failed.emit(index, str(exc))
                            continue
                        if self.cancel.is_set() or status == "canceled":
                            continue
                        if status == "ok":
                            self.file_processed.emit(row, payload)
                        else:
                            self.file_failed.emit(row, payload)
        except Exception as exc:
            if not self.cancel.is_set():
                for index in pending.values():
                    self.file_failed.emit(index, str(exc))
        finally:
            self._process_cancel = None


class RinexFilterTab(QWidget):
    """GUI and processing workflow for the RINEX Filter module."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self.imported_files: list[str] = []
        self.atx_source_path: str | None = None
        self.atx_formatted_path: str | None = None
        self.atx_date_ranges: list[DateRange] = []
        self._filter_worker: (
            _RinexFilterWorker | _RinexFilterParallelWorker | None
        ) = None

        root_layout = QHBoxLayout(self)

        left_panel = QWidget()
        left_panel.setFixedWidth(265)
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 0, 0)

        file_buttons = QHBoxLayout()
        self.import_button = QPushButton("Import\nObservation Files")
        self.import_button.setMinimumHeight(55)
        self.clear_button = QPushButton("Clear List")
        self.clear_button.setMinimumHeight(55)
        file_buttons.addWidget(self.import_button)
        file_buttons.addWidget(self.clear_button)
        left_layout.addLayout(file_buttons)

        atx_layout = QHBoxLayout()
        atx_label = QLabel("ATX File(s)")
        self.atx_file = QLineEdit()
        self.atx_file.setReadOnly(True)
        self.atx_button = QPushButton("...")
        self.atx_button.setFixedWidth(30)
        atx_layout.addWidget(atx_label)
        atx_layout.addWidget(self.atx_file, 1)
        atx_layout.addWidget(self.atx_button)
        left_layout.addLayout(atx_layout)

        process_buttons = QHBoxLayout()
        self.start_button = QPushButton("START\nPROCESS")
        self.start_button.setMinimumHeight(44)
        self.terminate_button = QPushButton("Terminate\nProcess")
        self.terminate_button.setMinimumHeight(44)
        self.start_button.setEnabled(False)
        self.terminate_button.setEnabled(False)
        process_buttons.addWidget(self.start_button)
        process_buttons.addWidget(self.terminate_button)
        left_layout.addLayout(process_buttons)

        self.parallel_checkbox = QCheckBox("Multi-Core Processing")
        self.parallel_checkbox.setChecked(False)
        self.parallel_checkbox.setToolTip(
            "Process one RINEX file per CPU task using independent processes; "
            "leave one logical CPU unallocated where possible."
        )
        left_layout.addWidget(self.parallel_checkbox)

        filtering_group = QGroupBox("Filtering Options")
        filtering_layout = QVBoxLayout(filtering_group)

        cutoff_layout = QHBoxLayout()
        self.cutoff_checkbox = QCheckBox("Cut-off Filter")
        self.cutoff_edit = QLineEdit()
        self.cutoff_edit.setFixedWidth(52)
        self.cutoff_edit.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.cutoff_edit.setEnabled(False)
        self.cutoff_edit.setToolTip("Elevation cut-off angle in degrees (0–90).")
        cutoff_layout.addWidget(self.cutoff_checkbox)
        cutoff_layout.addStretch()
        cutoff_layout.addWidget(self.cutoff_edit)
        filtering_layout.addLayout(cutoff_layout)

        self.gnss_filter_checkbox = QCheckBox("GNSS Filter for removing")
        filtering_layout.addWidget(self.gnss_filter_checkbox)

        self.gnss_selector = GnssSelector()
        for checkbox in self.gnss_selector.checkboxes.values():
            checkbox.setChecked(False)
        filtering_layout.addWidget(self.gnss_selector)
        left_layout.addWidget(filtering_group)
        left_layout.addStretch()

        self.file_table = FileTable(["File Name", "Start Epoch", "Status", "Progress"])
        self.file_table.setColumnWidth(0, 300)
        self.file_table.setColumnWidth(1, 160)
        # Status takes the spare width; the trailing Progress column stays narrow.
        table_header = self.file_table.horizontalHeader()
        table_header.setStretchLastSection(False)
        table_header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.file_table.setColumnWidth(3, 80)

        root_layout.addWidget(left_panel)
        root_layout.addWidget(self.file_table, 1)

        self.import_button.clicked.connect(self.import_observation_files)
        self.clear_button.clicked.connect(self.clear_list)
        self.atx_button.clicked.connect(self.select_atx_file)
        self.start_button.clicked.connect(self.start_process)
        self.terminate_button.clicked.connect(self.terminate_process)
        self.cutoff_checkbox.toggled.connect(self._update_cutoff_ui)
        self.gnss_filter_checkbox.toggled.connect(self._update_gnss_filter_ui)

        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._stop_before_exit)

        self._update_cutoff_ui()
        self._update_gnss_filter_ui()

    def SetAtxSelection(
        self,
        sourcePath: str | None,
        formattedPath: str | None,
        dateRanges: list[DateRange],
    ) -> None:
        """Apply the default/shared ANTEX selection at application startup."""

        self.atx_source_path = sourcePath
        self.atx_formatted_path = formattedPath
        self.atx_date_ranges = list(dateRanges or [])

        display_path = sourcePath or formattedPath or ""
        self.atx_file.setText(Path(display_path).name if display_path else "")
        self.atx_file.setToolTip(display_path)

    def select_atx_file(self) -> None:
        if self._filter_worker is not None:
            return

        selected, _ = QFileDialog.getOpenFileName(
            self,
            "Select ANTEX File",
            "",
            "ANTEX files (*.atx *.ATX);;All files (*)",
        )
        if not selected:
            return

        try:
            formatted_path, ranges = atxProcessor().FormatAndReadATX(selected)
        except (OSError, ValueError, RuntimeError, IndexError) as exc:
            QMessageBox.warning(
                self,
                "ATX Error",
                f"Unable to load ANTEX file:\n{selected}\n\n{exc}",
            )
            return

        self.SetAtxSelection(selected, formatted_path, ranges)

    def import_observation_files(self) -> None:
        if self._filter_worker is not None:
            return

        files, _ = QFileDialog.getOpenFileNames(
            self,
            "Import RINEX Observation Files",
            "",
            OBSERVATION_FILE_FILTER,
        )
        if not files:
            return
        files = prepare_imported_observations(self, files)

        known_paths = {str(Path(path).resolve()) for path in self.imported_files}

        for selected_path in files:
            path = Path(selected_path)
            normalized = str(path.resolve())
            if normalized in known_paths or not path.is_file():
                continue

            try:
                if path.stat().st_size <= 0:
                    continue
            except OSError:
                continue

            known_paths.add(normalized)
            self.imported_files.append(normalized)

            is_compact = path.suffix.lower() == ".crx" or (
                len(path.suffix) == 4
                and path.suffix[-1].lower() == "d"
                and path.suffix[1:3].isdigit()
            )

            first_epoch = None if is_compact else zUtil.GetFirstEpochFromFile(normalized)
            start_text = (
                first_epoch.strftime("%Y-%m-%d %H:%M:%S")
                if first_epoch is not None
                else "N/A (compact RINEX)" if is_compact else "N/A"
            )

            row = self.file_table.rowCount()
            self.file_table.insertRow(row)

            file_item = QTableWidgetItem(path.name)
            file_item.setToolTip(normalized)
            self.file_table.setItem(row, 0, file_item)
            self.file_table.setItem(row, 1, QTableWidgetItem(start_text))
            self.file_table.setItem(row, 2, QTableWidgetItem("Waiting"))
            self.file_table.setItem(row, 3, QTableWidgetItem("0%"))

        self.start_button.setEnabled(bool(self.imported_files))

    def clear_list(self) -> None:
        if self._filter_worker is not None:
            return

        release_imported_observations(self)
        self.imported_files.clear()
        self.file_table.setRowCount(0)
        self.start_button.setEnabled(False)
        self.terminate_button.setEnabled(False)

    def _update_cutoff_ui(self) -> None:
        self.cutoff_edit.setEnabled(
            self.cutoff_checkbox.isChecked() and self._filter_worker is None
        )

    def _update_gnss_filter_ui(self) -> None:
        enabled = (
            self.gnss_filter_checkbox.isChecked()
            and self._filter_worker is None
        )
        for checkbox in self.gnss_selector.checkboxes.values():
            checkbox.setEnabled(enabled)

    def selected_gnss_systems(self) -> list[str]:
        """Return selected constellations that should be removed."""

        if not self.gnss_filter_checkbox.isChecked():
            return []
        return self.gnss_selector.selected_systems()

    def current_filter_options(self) -> RinexFilterOptions:
        """Return validated filtering selections from the GUI."""

        return build_filter_options(
            cutoff_enabled=self.cutoff_checkbox.isChecked(),
            cutoff_text=self.cutoff_edit.text(),
            gnss_filter_enabled=self.gnss_filter_checkbox.isChecked(),
            selected_systems=self.gnss_selector.selected_systems(),
        )

    def start_process(self) -> None:
        if not self.imported_files or self._filter_worker is not None:
            return

        if not self.cutoff_checkbox.isChecked() and not self.gnss_filter_checkbox.isChecked():
            QMessageBox.warning(
                self,
                "Filtering Option",
                "Select Cut-off Filter or GNSS Filter for removing before starting.",
            )
            return

        try:
            options = self.current_filter_options()
        except ValueError as exc:
            QMessageBox.warning(
                self,
                "Invalid Filter Input",
                str(exc),
            )
            return
        if not ensure_imported_observations(self, self.imported_files):
            return

        for row in range(self.file_table.rowCount()):
            item = self.file_table.item(row, 2)
            if item is not None:
                item.setText("Waiting")
                item.setToolTip("")
            self._set_progress(row, 0)

        self._set_processing_controls(True)

        worker_type = (
            _RinexFilterParallelWorker
            if self.parallel_checkbox.isChecked()
            else _RinexFilterWorker
        )
        worker = worker_type(
            self.imported_files,
            options,
            self.atx_date_ranges,
            self,
        )
        self._filter_worker = worker
        worker.file_started.connect(self._on_file_started)
        worker.file_progress.connect(self._set_progress)
        worker.file_processed.connect(self._on_file_processed)
        worker.file_processed.connect(self._on_file_completed)
        worker.file_failed.connect(self._on_file_failed)
        worker.navigation_warning.connect(self._on_navigation_warning)
        worker.finished.connect(self._on_worker_finished)
        worker.start()

    def _set_processing_controls(self, processing: bool) -> None:
        self.import_button.setEnabled(not processing)
        self.clear_button.setEnabled(not processing)
        self.atx_button.setEnabled(not processing)
        self.start_button.setEnabled(not processing and bool(self.imported_files))
        self.terminate_button.setEnabled(processing)
        self.parallel_checkbox.setEnabled(not processing)
        self.cutoff_checkbox.setEnabled(not processing)
        self.gnss_filter_checkbox.setEnabled(not processing)
        self._update_cutoff_ui()
        self._update_gnss_filter_ui()

    def _on_file_started(self, row: int) -> None:
        item = self.file_table.item(row, 2)
        if item is not None:
            item.setText("Working...")
            item.setToolTip("")

    def _set_progress(self, row: int, percent: int) -> None:
        item = self.file_table.item(row, 3)
        if item is None:
            item = QTableWidgetItem()
            self.file_table.setItem(row, 3, item)
        item.setText(f"{percent}%")

    def _on_file_completed(self, row: int, _result: RinexFilterResult) -> None:
        # The filter returned a result (written or skipped), so this file is
        # complete. Errors and cancellations keep the last reported percentage.
        self._set_progress(row, 100)

    def _on_file_processed(self, row: int, result: RinexFilterResult) -> None:
        item = self.file_table.item(row, 2)
        if item is None:
            return

        if result.skipped:
            item.setText("Skipped (no coordinates)")
            item.setToolTip(result.skip_reason or "RINEX file skipped.")
            return

        item.setText("Finished")
        details = [
            f"Filtered RINEX: {result.output_path}",
            f"Epochs processed: {result.epochs_processed}",
            f"Removed below cut-off: {result.satellites_removed_cutoff}",
        ]
        if result.satellites_removed_gnss:
            details.append(
                f"Removed by GNSS filter: {result.satellites_removed_gnss}"
            )
        if result.elevations_unavailable:
            details.append(
                "Elevation unavailable (records kept): "
                f"{result.elevations_unavailable}"
            )
        item.setToolTip("\n".join(details))

    def _on_file_failed(self, row: int, message: str) -> None:
        item = self.file_table.item(row, 2)
        if item is not None:
            if message.startswith("Compact RINEX"):
                item.setText("Unsupported (compact RINEX)")
            elif "Navigation data file not found" in message:
                item.setText("Navigation Error")
            else:
                item.setText("File Error")
            item.setToolTip(message)

    def _on_navigation_warning(self, message: str) -> None:
        QMessageBox.warning(
            self,
            "Navigation Download",
            message,
        )

    def _on_worker_finished(self) -> None:
        worker = self._filter_worker
        was_canceled = worker is not None and worker.cancel.is_set()

        if worker is not None:
            worker.wait()
            worker.deleteLater()
        self._filter_worker = None
        release_imported_observations(self)

        for row in range(self.file_table.rowCount()):
            item = self.file_table.item(row, 2)
            if item is not None and item.text() in ("Waiting", "Working..."):
                item.setText("Canceled" if was_canceled else "File Error")

        self._set_processing_controls(False)

    def terminate_process(self) -> None:
        if self._filter_worker is not None:
            if isinstance(self._filter_worker, _RinexFilterParallelWorker):
                self._filter_worker.request_cancel()
            else:
                self._filter_worker.cancel.set()
            self.terminate_button.setEnabled(False)

    def _stop_before_exit(self) -> None:
        if self._filter_worker is not None:
            if isinstance(self._filter_worker, _RinexFilterParallelWorker):
                self._filter_worker.request_cancel()
            else:
                self._filter_worker.cancel.set()
            self._filter_worker.wait()
        release_imported_observations(self)
