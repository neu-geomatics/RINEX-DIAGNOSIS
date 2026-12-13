import asyncio
import multiprocessing
import os
import threading
from concurrent.futures import (
    FIRST_COMPLETED,
    Future,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
    wait,
)
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFileDialog,
    QMessageBox,
    QProgressDialog,
    QTableWidgetItem,
)

from rinex_diagnosis.BasicHandler import ProcessingCanceled
from rinex_diagnosis.CarrierToNoise import CarrierToNoise
from rinex_diagnosis.gui.observation_import import (
    OBSERVATION_FILE_FILTER,
    ensure_imported_observations,
    prepare_imported_observations,
    release_imported_observations,
)
from rinex_diagnosis.gui.tabs.gnss_visibility_workflow import (
    GnssVisibilityWorkflowMixin,
)
from rinex_diagnosis.gVar import gVar
from rinex_diagnosis.process_cancel import ProcessStopFlag
from rinex_diagnosis.zUtil import zUtil

# The process initializer receives a multiprocessing Event through the spawn
# context. Qt objects and threading.Event objects are never sent to child jobs.
_carrier_worker_cancel_event = None
# Optional shared integer array with one percentage per table row.
_carrier_worker_progress = None


def _initialize_carrier_process(cancel_event, progress_array=None) -> None:
    global _carrier_worker_cancel_event, _carrier_worker_progress
    _carrier_worker_cancel_event = cancel_event
    _carrier_worker_progress = progress_array


def _run_carrier_file_in_process(
    file_path: str,
    selected_systems: list[str],
    export_format: str,
    cutoff_input: int | None,
    date_ranges: list,
    generate_plots: bool,
    row: int | None = None,
) -> list[str]:
    """One independent RINEX file per CPU process; Windows-spawn safe."""
    cancel_event = _carrier_worker_cancel_event
    if cancel_event is not None and cancel_event.is_set():
        raise ProcessingCanceled()

    progress = None
    if _carrier_worker_progress is not None and row is not None:
        def progress(percent: int) -> None:
            _carrier_worker_progress[row] = percent

    if generate_plots:
        task = CarrierToNoise.RunCutoffPLOT(
            file_path,
            selected_systems,
            export_format,
            cutoff_input,
            cancel_event,
            date_ranges,
        )
    elif cutoff_input is None:
        task = CarrierToNoise.Run(
            file_path,
            selected_systems,
            export_format,
            cancel_event,
            date_ranges,
            progress=progress,
        )
    else:
        task = CarrierToNoise.RunCutoff(
            file_path,
            selected_systems,
            export_format,
            cutoff_input,
            cancel_event,
            date_ranges,
            progress=progress,
        )

    return asyncio.run(task)


class CarrierToNoiseWorkflowMixin(GnssVisibilityWorkflowMixin):
    def _initialize_carrier_to_noise_workflow(self) -> None:
        self._cancel_event = threading.Event()
        self._is_processing = False
        self.userSelectedSys3: list[str] = []

        self._carrier_executor: ThreadPoolExecutor | None = None
        self._carrier_future: Future | None = None
        self._carrier_operation = "idle"
        self._carrier_multicore_enabled = False
        self._carrier_process_cancel_event = None

        self._carrier_state_lock = threading.Lock()
        self._carrier_status_updates: dict[int, str] = {}
        self._carrier_progress_updates: dict[int, int] = {}
        self._carrier_background_message = ""
        self._carrier_plot_progress: tuple[str, int | None, int | None] | None = None
        self._carrier_progress_dialog: QProgressDialog | None = None

        self._carrier_timer = QTimer(self)
        self._carrier_timer.setInterval(50)
        self._carrier_timer.timeout.connect(self._poll_carrier_processing)

        self.import_button.clicked.connect(self.ImportRinexFiles)
        self.clear_button.clicked.connect(self.button7_Click)
        self.start_button.clicked.connect(self.button8_Click)
        self.stop_button.clicked.connect(self.button15_Click)
        self.graph_button.clicked.connect(self.button10_Click)
        self.atx_button.clicked.connect(self.selectAtxFile_Click)
        self.cutoff_checkbox.toggled.connect(self._update_cutoff_ui)

        # Allow Ctrl/Shift selection of several processed RINEX files.
        self.file_table.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self.graph_button.setText(
            "Generate SNR-elev\nplots of the\nselected RINEX"
        )
        self.graph_button.setToolTip(
            "Generate SNR-elev plots of the selected RINEX"
        )
        self.graph_button.setMinimumHeight(60)

        self._update_cutoff_ui()

    def _set_background_state(
        self,
        progress: int | None,
        currentProcess: str | None,
    ) -> None:
        # Navigation preparation is inherited from GNSS Visibility. Forward
        # its messages to the SNR plot progress dialog without accessing Qt
        # widgets from the worker thread.
        _ = progress
        if currentProcess is not None:
            with self._carrier_state_lock:
                self._carrier_background_message = currentProcess
                if self._carrier_operation == "plot":
                    self._carrier_plot_progress = (currentProcess, None, None)

    def _queue_carrier_plot_progress(
        self,
        message: str,
        completed: int | None = None,
        total: int | None = None,
    ) -> None:
        with self._carrier_state_lock:
            self._carrier_plot_progress = (message, completed, total)

    def _set_carrier_status_from_worker(self, row: int, status: str) -> None:
        with self._carrier_state_lock:
            self._carrier_status_updates[row] = status

    def _set_carrier_progress_from_worker(self, row: int, percent: int) -> None:
        with self._carrier_state_lock:
            self._carrier_progress_updates[row] = percent

    def _set_progress_cell(self, row: int, text: str) -> None:
        item = self.file_table.item(row, 3)
        if item is None:
            item = QTableWidgetItem()
            self.file_table.setItem(row, 3, item)
        item.setText(text)

    def _set_status_cell(self, row: int, status: str) -> None:
        item = self.file_table.item(row, 2)
        if item is None:
            item = QTableWidgetItem()
            self.file_table.setItem(row, 2, item)

        item.setText(status)

        if status == "Waiting":
            color = QColor("tomato")
        elif status == "Working":
            color = QColor("green")
        elif status == "Finished":
            color = QColor("wheat")
        elif status in ("Error", "File Error"):
            color = QColor("red")
        elif status == "Canceled":
            color = QColor("orange")
        elif status == "Creating Plots...":
            color = QColor("khaki")
        else:
            color = QColor("white")

        item.setBackground(color)

    def _clear_other_visibility_tables(self) -> None:
        window = self.window()
        for attributeName in ("gnss_visibility_tab", "cycle_slip_tab"):
            tab = getattr(window, attributeName, None)
            if tab is not None and hasattr(tab, "file_table"):
                tab.file_table.setRowCount(0)

    def ImportRinexFiles(self) -> None:
        if self._is_processing:
            return

        files, _ = QFileDialog.getOpenFileNames(
            self,
            "Select Files",
            "",
            OBSERVATION_FILE_FILTER,
        )

        if not files:
            return

        release_imported_observations(self)
        files = prepare_imported_observations(self, files)
        self._clear_other_visibility_tables()
        self.file_table.setRowCount(0)
        gVar.importedFilesPaths.clear()
        gVar.allEpochStartsOfFiles.clear()

        for filePath in files:
            rinexVersion = zUtil.GetRinexVersion(filePath)
            if rinexVersion < 3.0 or rinexVersion >= 5.0:
                continue

            startEpoch = zUtil.GetFirstEpochFromFile(filePath)
            if startEpoch is not None:
                startEpochDisplay = startEpoch.strftime("%Y-%m-%d %H:%M:%S")
                status = "Waiting"
                if startEpoch not in gVar.allEpochStartsOfFiles:
                    gVar.allEpochStartsOfFiles.append(startEpoch)
            else:
                startEpochDisplay = "N/A - Check File"
                status = "Error"

            row = self.file_table.rowCount()
            self.file_table.insertRow(row)
            self.file_table.setItem(row, 0, QTableWidgetItem(Path(filePath).name))
            self.file_table.setItem(row, 1, QTableWidgetItem(startEpochDisplay))
            self.file_table.setItem(row, 2, QTableWidgetItem(status))
            self._set_status_cell(row, status)
            self._set_progress_cell(row, "0%")
            gVar.importedFilesPaths.append(filePath)

    def button7_Click(self) -> None:
        if self._is_processing:
            return

        release_imported_observations(self)
        gVar.importedFilesPaths.clear()
        gVar.allEpochStartsOfFiles.clear()
        self.file_table.setRowCount(0)

    def _get_selected_export_format(self) -> str:
        if self.xlsx_radio.isChecked():
            return "excel"
        if self.txt_radio.isChecked():
            return "txt"
        return "none"

    def _collect_selected_systems(self) -> list[str]:
        selectedSystems: list[str] = []
        for systemName in self.gnss_selector.selected_systems():
            systemCode = self.GetSystemCode(systemName)
            if systemCode:
                selectedSystems.append(systemCode)
        return selectedSystems

    def _validate_atx(self) -> bool:
        if self.atx_date_ranges:
            return True

        QMessageBox.information(
            self,
            "Rinex Diagnosis",
            (
                "ATX data not loaded. Select a valid ANTEX .atx file "
                "before processing."
            ),
        )
        return False

    def _read_cutoff(self) -> int | None:
        try:
            return int(self.cutoff_edit.text())
        except ValueError:
            QMessageBox.warning(
                self,
                "Input Error",
                "Invalid cutoff value. Please enter a valid integer.",
            )
            return None

    def button8_Click(self) -> None:
        if self._is_processing:
            return

        if self.file_table.rowCount() == 0:
            QMessageBox.information(
                self,
                "Rinex Diagnosis",
                (
                    "No files imported, in order to process, import "
                    "observation files first"
                ),
            )
            return

        if not self._validate_atx():
            return

        cutoffInput = None
        if self.cutoff_checkbox.isChecked():
            cutoffInput = self._read_cutoff()
            if cutoffInput is None:
                return

        self.userSelectedSys3 = self._collect_selected_systems()
        exportFormat = self._get_selected_export_format()
        filePaths = list(gVar.importedFilesPaths)
        dateRanges = list(self.atx_date_ranges)

        if not ensure_imported_observations(self, filePaths):
            return

        for row in range(self.file_table.rowCount()):
            self._set_progress_cell(row, "0%")

        self._start_carrier_future(
            self._run_carrier_batch_worker,
            filePaths,
            list(self.userSelectedSys3),
            exportFormat,
            cutoffInput,
            dateRanges,
            operation="process",
        )

    def _run_carrier_parallel_files(
        self,
        selected_files: list[tuple[int, str]],
        selected_systems: list[str],
        export_format: str,
        cutoff_input: int | None,
        date_ranges: list,
        *,
        generate_plots: bool,
    ) -> None:
        """Run RINEX-level CPU jobs and collect individual file statuses."""
        if not selected_files:
            return

        context = multiprocessing.get_context("spawn")
        cancel_event = ProcessStopFlag(context)
        self._carrier_process_cancel_event = cancel_event

        # Keep one logical CPU free, with no superfluous workers for small batches.
        hostProcessorCount = os.cpu_count() or 1
        maxSemaphoreConcurrent = max(1, hostProcessorCount - 1)
        max_workers = min(len(selected_files), maxSemaphoreConcurrent)
        if self._cancel_event.is_set():
            cancel_event.set()
            self._carrier_process_cancel_event = None
            raise ProcessingCanceled()

        completed = 0
        total = len(selected_files)
        status = "Creating Plots..." if generate_plots else "Working"
        for row, _ in selected_files:
            self._set_carrier_status_from_worker(row, status)

        # Children write each file's percentage into a shared integer array
        # indexed by table row (output processing only, not SNR plots).
        progress = None
        shown: dict[int, int] = {}
        if not generate_plots:
            progress = context.RawArray(
                "i", max(row for row, _ in selected_files) + 1,
            )
            shown = {row: 0 for row, _ in selected_files}

        try:
            with ProcessPoolExecutor(
                max_workers=max_workers,
                mp_context=context,
                initializer=_initialize_carrier_process,
                initargs=(cancel_event, progress),
            ) as executor:
                futures = {
                    executor.submit(
                        _run_carrier_file_in_process,
                        file_path,
                        selected_systems,
                        export_format,
                        cutoff_input,
                        date_ranges,
                        generate_plots,
                        row,
                    ): (row, file_path)
                    for row, file_path in selected_files
                }
                pending = set(futures)
                try:
                    while pending:
                        if self._cancel_event.is_set():
                            raise ProcessingCanceled()

                        done, pending = wait(
                            pending,
                            timeout=0.15,
                            return_when=FIRST_COMPLETED,
                        )
                        if progress is not None:
                            for future in pending:
                                row = futures[future][0]
                                if progress[row] != shown[row]:
                                    shown[row] = progress[row]
                                    self._set_carrier_progress_from_worker(
                                        row, shown[row],
                                    )
                        for future in done:
                            row, file_path = futures[future]
                            try:
                                future.result()
                            except ProcessingCanceled:
                                raise
                            except Exception as error:
                                self._set_carrier_status_from_worker(row, "Error")
                                raise RuntimeError(
                                    f"{Path(file_path).name}: {error}"
                                ) from error
                            completed += 1
                            self._set_carrier_status_from_worker(row, "Finished")
                            if progress is not None:
                                self._set_carrier_progress_from_worker(row, 100)
                            if generate_plots:
                                self._queue_carrier_plot_progress(
                                    f"Finished SNR PDF: {Path(file_path).name} "
                                    f"({completed}/{total} files)",
                                    completed,
                                    total,
                                )
                except BaseException:
                    cancel_event.set()
                    for future in pending:
                        future.cancel()
                    raise
        finally:
            self._carrier_process_cancel_event = None

    def _run_carrier_batch_worker(
        self,
        filePaths: list[str],
        selectedSystems: list[str],
        exportFormat: str,
        cutoffInput: int | None,
        dateRanges: list,
    ) -> None:
        try:
            if cutoffInput is not None:
                asyncio.run(
                    self.EnsureNavigationFilesForImportedFilesAsync(filePaths)
                )

            if self._carrier_multicore_enabled:
                self._run_carrier_parallel_files(
                    list(enumerate(filePaths)),
                    selectedSystems,
                    exportFormat,
                    cutoffInput,
                    dateRanges,
                    generate_plots=False,
                )
                return

            for row, filePath in enumerate(filePaths):
                if self._cancel_event.is_set():
                    raise ProcessingCanceled()

                self._set_carrier_status_from_worker(row, "Working")

                def progress(percent: int, row=row) -> None:
                    self._set_carrier_progress_from_worker(row, percent)

                if cutoffInput is None:
                    asyncio.run(
                        CarrierToNoise.Run(
                            filePath,
                            selectedSystems,
                            exportFormat,
                            self._cancel_event,
                            dateRanges,
                            progress=progress,
                        )
                    )
                else:
                    asyncio.run(
                        CarrierToNoise.RunCutoff(
                            filePath,
                            selectedSystems,
                            exportFormat,
                            cutoffInput,
                            self._cancel_event,
                            dateRanges,
                            progress=progress,
                        )
                    )

                self._set_carrier_status_from_worker(row, "Finished")
                self._set_carrier_progress_from_worker(row, 100)

        except ProcessingCanceled:
            for row in range(len(filePaths)):
                with self._carrier_state_lock:
                    current = self._carrier_status_updates.get(row)
                if current == "Working":
                    self._set_carrier_status_from_worker(row, "Canceled")
            raise

    def button15_Click(self) -> None:
        if not self._is_processing:
            return

        self._cancel_event.set()
        if self._carrier_process_cancel_event is not None:
            self._carrier_process_cancel_event.set()
        self.stop_button.setEnabled(False)

    def button10_Click(self) -> None:
        if self._is_processing:
            return

        if self.file_table.rowCount() == 0:
            QMessageBox.information(
                self,
                "Rinex Diagnosis",
                "No files imported. Import observation files first.",
            )
            return

        selectedRows = self.file_table.selectionModel().selectedRows()
        if not selectedRows:
            QMessageBox.information(self, "Rinex Diagnosis", "No item selected.")
            return

        if not self._validate_atx():
            return

        cutoffInput = None
        if self.cutoff_checkbox.isChecked():
            cutoffInput = self._read_cutoff()
            if cutoffInput is None:
                return

        rows = sorted({index.row() for index in selectedRows})
        if any(row < 0 or row >= len(gVar.importedFilesPaths) for row in rows):
            QMessageBox.warning(
                self,
                "Rinex Diagnosis",
                "The selected RINEX file path is unavailable.",
            )
            return

        selectedSystems = self._collect_selected_systems()
        exportFormat = self._get_selected_export_format()
        selectedFiles = [(row, gVar.importedFilesPaths[row]) for row in rows]
        dateRanges = list(self.atx_date_ranges)

        if not ensure_imported_observations(
            self, [filePath for _, filePath in selectedFiles],
        ):
            return

        # SNR plots report through their own progress dialog; clear the
        # output-processing percentage so it is not mistaken for plot progress.
        for row, _ in selectedFiles:
            self._set_progress_cell(row, "")

        self._start_carrier_future(
            self._run_carrier_plot_worker,
            selectedFiles,
            selectedSystems,
            exportFormat,
            cutoffInput,
            dateRanges,
            operation="plot",
        )

    def _run_carrier_plot_worker(
        self,
        selectedFiles: list[tuple[int, str]],
        selectedSystems: list[str],
        exportFormat: str,
        cutoffInput: int | None,
        dateRanges: list,
    ) -> None:
        for row, _ in selectedFiles:
            self._set_carrier_status_from_worker(row, "Creating Plots...")

        self._queue_carrier_plot_progress("Preparing broadcast navigation files...")
        asyncio.run(
            self.EnsureNavigationFilesForImportedFilesAsync(
                [filePath for _, filePath in selectedFiles]
            )
        )

        if self._carrier_multicore_enabled:
            self._queue_carrier_plot_progress(
                f"Generating SNR PDFs in parallel (0/{len(selectedFiles)} files)",
                0,
                len(selectedFiles),
            )
            self._run_carrier_parallel_files(
                selectedFiles,
                selectedSystems,
                exportFormat,
                cutoffInput,
                dateRanges,
                generate_plots=True,
            )
            return

        for fileNumber, (row, filePath) in enumerate(selectedFiles, start=1):
            if self._cancel_event.is_set():
                raise ProcessingCanceled()

            fileLabel = (
                f"{Path(filePath).name} "
                f"(file {fileNumber}/{len(selectedFiles)})"
            )
            self._queue_carrier_plot_progress(f"Reading observations: {fileLabel}...")

            def update_plot_progress(
                stage: str,
                completed: int,
                total: int,
                satellite: str,
                snrType: str,
            ) -> None:
                if stage == "preparing":
                    self._queue_carrier_plot_progress(
                        f"Preparing SNR plot data: {fileLabel}..."
                    )
                elif stage == "plots":
                    if total:
                        self._queue_carrier_plot_progress(
                            f"Generating SNR plots: {fileLabel} (0/{total})",
                            0,
                            total,
                        )
                    else:
                        self._queue_carrier_plot_progress(
                            f"No valid SNR plots for {fileLabel}; saving report..."
                        )
                elif stage == "page":
                    self._queue_carrier_plot_progress(
                        f"Generating {fileLabel}: {satellite} {snrType} "
                        f"({completed}/{total})",
                        completed,
                        total,
                    )
                elif stage == "saving":
                    self._queue_carrier_plot_progress(
                        f"Saving SNR PDF: {fileLabel}..."
                    )

            asyncio.run(
                CarrierToNoise.RunCutoffPLOT(
                    filePath,
                    selectedSystems,
                    exportFormat,
                    cutoffInput,
                    self._cancel_event,
                    dateRanges,
                    progress_callback=update_plot_progress,
                )
            )
            self._set_carrier_status_from_worker(row, "Finished")
            self._queue_carrier_plot_progress(f"Finished: {fileLabel}")

    def _start_carrier_future(
        self,
        function,
        *args,
        operation: str,
    ) -> None:
        self._cancel_event.clear()
        self._carrier_multicore_enabled = self.parallel_checkbox.isChecked()
        self._is_processing = True
        self._carrier_operation = operation
        self._set_processing_controls(True)

        if operation == "plot":
            with self._carrier_state_lock:
                self._carrier_plot_progress = None
            progress = QProgressDialog(self)
            progress.setWindowTitle("Generating SNR Plots")
            progress.setLabelText("Preparing SNR-elevation plot data...")
            progress.setRange(0, 0)
            progress.setCancelButton(None)
            progress.setWindowModality(Qt.WindowModality.WindowModal)
            progress.setMinimumDuration(0)
            progress.setAutoClose(False)
            progress.setAutoReset(False)
            self._carrier_progress_dialog = progress
            progress.show()

        self._carrier_executor = ThreadPoolExecutor(max_workers=1)
        self._carrier_future = self._carrier_executor.submit(function, *args)
        self._carrier_timer.start()

    def _poll_carrier_processing(self) -> None:
        with self._carrier_state_lock:
            updates = dict(self._carrier_status_updates)
            self._carrier_status_updates.clear()
            progressUpdates = dict(self._carrier_progress_updates)
            self._carrier_progress_updates.clear()
            plotProgress = self._carrier_plot_progress
            self._carrier_plot_progress = None

        for row, status in updates.items():
            if 0 <= row < self.file_table.rowCount():
                self._set_status_cell(row, status)

        for row, percent in progressUpdates.items():
            if 0 <= row < self.file_table.rowCount():
                self._set_progress_cell(row, f"{percent}%")

        if plotProgress is not None and self._carrier_progress_dialog is not None:
            message, completed, total = plotProgress
            progress = self._carrier_progress_dialog
            progress.setLabelText(message)
            if completed is None or total is None or total <= 0:
                progress.setRange(0, 0)
            else:
                if progress.minimum() != 0 or progress.maximum() != total:
                    progress.setRange(0, total)
                progress.setValue(min(completed, total))

        if self._carrier_future is None or not self._carrier_future.done():
            return

        self._carrier_timer.stop()
        if self._carrier_progress_dialog is not None:
            self._carrier_progress_dialog.close()
            self._carrier_progress_dialog.deleteLater()
            self._carrier_progress_dialog = None
        future = self._carrier_future
        self._carrier_future = None

        try:
            future.result()
        except ProcessingCanceled:
            for row in range(self.file_table.rowCount()):
                item = self.file_table.item(row, 2)
                if item is not None and item.text() in (
                    "Working",
                    "Creating Plots...",
                ):
                    self._set_status_cell(row, "Canceled")
        except Exception as ex:
            QMessageBox.critical(
                self,
                "Error",
                "Unexpected error: " + str(ex),
            )
            for row in range(self.file_table.rowCount()):
                item = self.file_table.item(row, 2)
                if item is not None and item.text() in (
                    "Working",
                    "Creating Plots...",
                ):
                    self._set_status_cell(row, "Error")
        finally:
            if self._carrier_executor is not None:
                self._carrier_executor.shutdown(wait=False)
            self._carrier_executor = None
            release_imported_observations(self)
            self._is_processing = False
            self._carrier_operation = "idle"
            self._carrier_multicore_enabled = False
            self._set_processing_controls(False)

    def _set_processing_controls(self, processing: bool) -> None:
        self.import_button.setEnabled(not processing)
        self.clear_button.setEnabled(not processing)
        self.start_button.setEnabled(not processing)
        self.graph_button.setEnabled(not processing)
        self.stop_button.setEnabled(processing)
        self.atx_button.setEnabled(not processing)
        self.cutoff_checkbox.setEnabled(not processing)
        self.parallel_checkbox.setEnabled(not processing)
        self.xlsx_radio.setEnabled(not processing)
        self.txt_radio.setEnabled(not processing)
        self.gnss_selector.setEnabled(not processing)
        self._update_cutoff_ui()
