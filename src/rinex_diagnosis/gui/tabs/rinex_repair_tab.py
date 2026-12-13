"""RINEX Repair tab: file selection and repair processing."""

import asyncio
import multiprocessing
import os
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from pathlib import Path
from threading import Event

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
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
from rinex_diagnosis.gui.tabs.rinex_repair_multiprocessing import (
    initialize_repair_worker,
    process_repair_task,
)
from rinex_diagnosis.gui.tabs.rinex_repair import (
    RepairResult,
    RinexRepairCancelled,
    RinexRepairError,
    needs_approx_position_navigation,
    needs_glonass_frequency_navigation,
    read_antex_prns,
    repair_broken_observations,
)
from rinex_diagnosis.gui.widgets.file_table import FileTable
from rinex_diagnosis.zUtil import zUtil


class _RinexRepairWorker(QThread):
    """One worker thread for the entire imported file list; no GUI access."""

    file_started = Signal(int)
    file_progress = Signal(int, int)
    file_processed = Signal(int, object)
    file_failed = Signal(int, str)

    def __init__(
        self, paths: list[str], atx_date_ranges: list[DateRange], parent: QWidget,
        *, atx_prns: frozenset[bytes] | None = None,
    ) -> None:
        super().__init__(parent)
        self.paths = tuple(paths)
        self.atx_index = atxProcessor.BuildRangeIndex(atx_date_ranges)
        self.has_atx = bool(atx_date_ranges)
        self.atx_prns = atx_prns
        self.cancel = Event()

    def run(self) -> None:
        # Header repairs need daily broadcast navigation only when required:
        # Header Case 1 for missing APPROX POSITION XYZ and Header Case 2 for
        # missing GLONASS SLOT / FRQ #. Reuse the existing BRDC acquisition.
        navigation_paths: list[str] = []
        for filename in self.paths:
            if self.cancel.is_set():
                return
            try:
                if (
                    needs_approx_position_navigation(filename)
                    or needs_glonass_frequency_navigation(filename)
                ):
                    navigation_paths.append(filename)
            except (RinexRepairError, OSError, ValueError):
                # The normal repair pass below reports the file-specific error.
                continue

        if navigation_paths:
            try:
                asyncio.run(
                    ensure_epoch_availability_navigation_files(
                        navigation_paths, self.cancel,
                    )
                )
            except ProcessingCanceled:
                return
            except (OSError, RuntimeError, ValueError):
                # Body repairs should still run. If navigation remains
                # unavailable, the per-file result reports which header
                # repair could not be completed.
                pass

        for index, filename in enumerate(self.paths):
            if self.cancel.is_set():
                break
            self.file_started.emit(index)
            try:
                result = repair_broken_observations(
                    filename, self.cancel, self.atx_index if self.has_atx else None,
                    atx_prns=self.atx_prns,
                    progress=lambda percent, row=index: self.file_progress.emit(row, percent),
                )
            except RinexRepairCancelled:
                break
            except (RinexRepairError, OSError, ValueError) as exc:
                self.file_failed.emit(index, str(exc))
            else:
                self.file_processed.emit(index, result)


class _RinexRepairParallelWorker(QThread):
    """Prepare navigation once, then process independent RINEX files via spawn."""

    file_started = Signal(int)
    file_progress = Signal(int, int)
    file_processed = Signal(int, object)
    file_failed = Signal(int, str)
    def __init__(
        self,
        paths: list[str],
        atx_date_ranges: list[DateRange],
        parent: QWidget,
        *, atx_prns: frozenset[bytes] | None = None,
    ) -> None:
        super().__init__(parent)
        self.paths = tuple(paths)
        self.atx_date_ranges = list(atx_date_ranges or [])
        self.atx_prns = atx_prns
        self.cancel = Event()
        self._process_cancel = None

    def request_cancel(self) -> None:
        self.cancel.set()
        if self._process_cancel is not None:
            self._process_cancel.set()

    def _prepare_navigation(self) -> bool:
        navigation_paths = []
        for path in self.paths:
            if self.cancel.is_set():
                return False
            try:
                if (
                    needs_approx_position_navigation(path)
                    or needs_glonass_frequency_navigation(path)
                ):
                    navigation_paths.append(path)
            except (RinexRepairError, OSError, ValueError):
                # The individual repair worker reports this file's error.
                continue

        if navigation_paths:
            try:
                asyncio.run(
                    ensure_epoch_availability_navigation_files(
                        navigation_paths, self.cancel,
                    )
                )
            except ProcessingCanceled:
                return False
            except (OSError, RuntimeError, ValueError):
                # Preserve best-effort navigation handling for header repairs.
                pass
        return not self.cancel.is_set()

    def run(self) -> None:
        if not self._prepare_navigation():
            return

        context = multiprocessing.get_context("spawn")
        max_workers = min(len(self.paths), max(1, (os.cpu_count() or 1) - 1))
        process_cancel = ProcessStopFlag(context)
        self._process_cancel = process_cancel
        if self.cancel.is_set():
            process_cancel.set()
            return

        # Send only plain RINEX paths, immutable options and ANTEX data to
        # child processes.  Never transfer QWidget/QThread or Qt signals.
        # Children write each file's percentage into a shared integer array.
        progress = context.RawArray("i", len(self.paths))
        shown = [0] * len(self.paths)
        remaining: dict = {}
        try:
            with ProcessPoolExecutor(
                max_workers=max_workers,
                mp_context=context,
                initializer=initialize_repair_worker,
                initargs=(self.atx_date_ranges, process_cancel, self.atx_prns, progress),
            ) as executor:
                for index, filename in enumerate(self.paths):
                    if self.cancel.is_set():
                        break
                    future = executor.submit(
                        process_repair_task,
                        index,
                        filename,
                    )
                    remaining[future] = index
                    self.file_started.emit(index)

                while remaining:
                    if self.cancel.is_set():
                        process_cancel.set()
                        for future in remaining:
                            future.cancel()
                    completed, _ = wait(
                        remaining, timeout=0.15, return_when=FIRST_COMPLETED,
                    )
                    for index in remaining.values():
                        if progress[index] != shown[index]:
                            shown[index] = progress[index]
                            self.file_progress.emit(index, shown[index])
                    for future in completed:
                        index = remaining.pop(future)
                        if future.cancelled():
                            continue
                        try:
                            row, outcome, value = future.result()
                        except Exception as exc:
                            if not self.cancel.is_set():
                                self.file_failed.emit(index, str(exc))
                            continue
                        if self.cancel.is_set() or outcome == "canceled":
                            continue
                        if outcome == "ok":
                            self.file_processed.emit(row, value)
                        else:
                            self.file_failed.emit(row, value)
        except Exception as exc:
            if not self.cancel.is_set():
                for index in remaining.values():
                    self.file_failed.emit(index, str(exc))
        finally:
            self._process_cancel = None


class RinexRepairTab(QWidget):
    """The minimal RINEX Repair GUI, independent of the other tabs' lists."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self.imported_files: list[str] = []
        self._repair_worker: (
            _RinexRepairWorker | _RinexRepairParallelWorker | None
        ) = None
        self.atx_source_path: str | None = None
        self.atx_date_ranges: list[DateRange] = []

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
        self.atx_file.setToolTip(
            "ANTEX satellite validity ranges are required for BDS-3 MEO checks."
        )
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
            "Process individual RINEX files in separate CPU processes; "
            "reserve one logical CPU."
        )
        left_layout.addWidget(self.parallel_checkbox)

        left_layout.addStretch()

        self.file_table = FileTable(["File Name", "Start Epoch", "Status", "Progress"])
        self.file_table.setColumnWidth(0, 220)
        self.file_table.setColumnWidth(1, 160)
        # Keep the long repair summaries in Status readable: Status takes the
        # spare width and the trailing Progress column stays narrow.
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
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._stop_before_exit)

    def SetAtxSelection(
        self,
        sourcePath: str | None,
        formattedPath: str | None,
        dateRanges: list[DateRange],
    ) -> None:
        """Apply the same startup ANTEX selection used by the other modules."""
        display_path = sourcePath or formattedPath or ""
        self.atx_source_path = sourcePath
        self.atx_date_ranges = list(dateRanges or [])
        self.atx_file.setText(Path(display_path).name if display_path else "")
        self.atx_file.setToolTip(display_path)

    def select_atx_file(self) -> None:
        if self._repair_worker is not None:
            return
        selected, _ = QFileDialog.getOpenFileName(
            self, "Select ANTEX File", "", "ANTEX files (*.atx *.ATX);;All files (*)",
        )
        if not selected:
            return
        try:
            _, ranges = atxProcessor().FormatAndReadATX(selected)
        except (OSError, ValueError, RuntimeError, IndexError) as exc:
            QMessageBox.warning(
                self, "ATX Error", f"Unable to load ANTEX file:\n{selected}\n\n{exc}",
            )
            return
        self.atx_source_path = selected
        self.atx_date_ranges = ranges
        self.atx_file.setText(Path(selected).name)
        self.atx_file.setToolTip(selected)

    def import_observation_files(self) -> None:
        if self._repair_worker is not None:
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

            known_paths.add(normalized)
            self.imported_files.append(normalized)

            # Compact RINEX must be decompressed by a later processor; do not
            # mislabel its unavailable first epoch as a damaged RINEX file.
            is_compact = path.suffix.lower() == ".crx" or (
                len(path.suffix) == 4
                and path.suffix[-1].lower() == "d"
                and path.suffix[1:3].isdigit()
            )
            first_epoch = (
                None if is_compact else zUtil.GetFirstEpochFromFile(normalized)
            )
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

        has_files = bool(self.imported_files)
        self.start_button.setEnabled(has_files)

    def clear_list(self) -> None:
        if self._repair_worker is not None:
            return
        release_imported_observations(self)
        self.imported_files.clear()
        self.file_table.setRowCount(0)
        self.start_button.setEnabled(False)
        self.terminate_button.setEnabled(False)

    def start_process(self) -> None:
        if not self.imported_files or self._repair_worker is not None:
            return
        try:
            atx_prns = read_antex_prns(self.atx_source_path) if self.atx_source_path else None
        except (OSError, RinexRepairError) as exc:
            QMessageBox.warning(self, "ATX Error", str(exc))
            return
        if not ensure_imported_observations(self, self.imported_files):
            return

        for row in range(self.file_table.rowCount()):
            item = self.file_table.item(row, 2)
            if item is not None:
                item.setText("Waiting")
                item.setToolTip("")
            self._set_progress(row, 0)
        self.import_button.setEnabled(False)
        self.clear_button.setEnabled(False)
        self.atx_button.setEnabled(False)
        self.start_button.setEnabled(False)
        self.parallel_checkbox.setEnabled(False)
        self.terminate_button.setEnabled(True)

        if self.parallel_checkbox.isChecked():
            worker = _RinexRepairParallelWorker(
                self.imported_files, self.atx_date_ranges, self,
                atx_prns=atx_prns,
            )
        else:
            worker = _RinexRepairWorker(
                self.imported_files, self.atx_date_ranges, self,
                atx_prns=atx_prns,
            )
        self._repair_worker = worker
        worker.file_started.connect(self._on_file_started)
        worker.file_progress.connect(self._set_progress)
        worker.file_processed.connect(self._on_file_processed)
        worker.file_processed.connect(self._on_file_completed)
        worker.file_failed.connect(self._on_file_failed)
        worker.finished.connect(self._on_worker_finished)
        worker.start()

    def _on_file_started(self, row: int) -> None:
        item = self.file_table.item(row, 2)
        if item is not None:
            item.setText("Working...")

    def _set_progress(self, row: int, percent: int) -> None:
        item = self.file_table.item(row, 3)
        if item is None:
            item = QTableWidgetItem()
            self.file_table.setItem(row, 3, item)
        item.setText(f"{percent}%")

    def _on_file_completed(self, row: int, _result: RepairResult) -> None:
        # The repair returned a result, so this file is complete. Errors and
        # cancellations keep the last reported percentage.
        self._set_progress(row, 100)

    def _on_file_processed(self, row: int, result: RepairResult) -> None:
        item = self.file_table.item(row, 2)
        if item is None:
            return

        status_parts: list[str] = []
        if result.structural_repairs:
            status_parts.append("broken observation data (fixed)")
        if result.duplicate_epochs:
            status_parts.append("Duplicate epochs (fixed)")
        if result.undefined_antex_records:
            status_parts.append("Undefined PRN in ANTEX file (removed)")
        if result.out_of_range_epochs:
            status_parts.append("Out of range data (fixed)")
        if result.approx_position_fixed:
            status_parts.append('Lack of "APPROX POSITION XYZ" (fixed)')
        elif result.approx_position_missing:
            status_parts.append('Lack of "APPROX POSITION XYZ" (not fixed)')
        if result.glonass_frequency_fixed:
            status_parts.append("Lacks of GLONASS frequency numbers (fixed)")
        elif result.glonass_frequency_missing:
            status_parts.append("Lacks of GLONASS frequency numbers (not fixed)")
        if result.time_interval_fixed:
            status_parts.append("Lacks of TIME_INTERVAL (fixed)")
        elif result.time_interval_missing:
            status_parts.append("Lacks of TIME_INTERVAL (not fixed)")

        item.setText(" + ".join(status_parts) if status_parts else "Healthy")

        details: list[str] = []
        if result.output_path is not None:
            details.append(f"Repaired file: {result.output_path}")
        if result.log_path is not None:
            details.append(f"Epoch error log: {result.log_path}")
        if result.approx_position_message:
            details.append(result.approx_position_message)
        if result.glonass_frequency_message:
            details.append(result.glonass_frequency_message)
        if result.time_interval_message:
            details.append(result.time_interval_message)
        if not details:
            details.append("No repair issue detected.")
        item.setToolTip("\n".join(details))

    def _on_file_failed(self, row: int, message: str) -> None:
        item = self.file_table.item(row, 2)
        if item is not None:
            item.setText(
                "Unsupported (compact RINEX)"
                if message.startswith("Compact RINEX")
                else "Navigation Error"
                if "Navigation data file not found" in message
                else "ATX required"
                if message.startswith("Select an ANTEX")
                else "File Error"
            )
            item.setToolTip(message)

    def _on_worker_finished(self) -> None:
        worker = self._repair_worker
        was_canceled = worker is not None and worker.cancel.is_set()
        if worker is not None:
            worker.wait()
            worker.deleteLater()
        self._repair_worker = None
        release_imported_observations(self)

        for row in range(self.file_table.rowCount()):
            item = self.file_table.item(row, 2)
            if item is not None and item.text() in ("Waiting", "Working..."):
                item.setText("Canceled" if was_canceled else "File Error")

        self.import_button.setEnabled(True)
        self.clear_button.setEnabled(True)
        self.atx_button.setEnabled(True)
        self.start_button.setEnabled(bool(self.imported_files))
        self.terminate_button.setEnabled(False)
        self.parallel_checkbox.setEnabled(True)

    def terminate_process(self) -> None:
        if self._repair_worker is not None:
            worker = self._repair_worker
            if hasattr(worker, "request_cancel"):
                worker.request_cancel()
            else:
                worker.cancel.set()
            self.terminate_button.setEnabled(False)

    def _stop_before_exit(self) -> None:
        if self._repair_worker is not None:
            worker = self._repair_worker
            if hasattr(worker, "request_cancel"):
                worker.request_cancel()
            else:
                worker.cancel.set()
            worker.wait()
        release_imported_observations(self)
