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

from PySide6.QtCore import QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QMessageBox, QTableWidgetItem

from rinex_diagnosis.BasicHandler import ProcessingCanceled
from rinex_diagnosis.CycleSlips import (
    CycleSlipFreeArc,
    CycleSlips,
    TurboEditConfig,
)
from rinex_diagnosis.FrequencyData import FrequencyData
from rinex_diagnosis.gui.observation_import import (
    ensure_imported_observations,
    release_imported_observations,
)
from rinex_diagnosis.gVar import gVar
from rinex_diagnosis.process_cancel import ProcessStopFlag
from rinex_diagnosis.Multipath import Multipath, MultipathFileResult
from rinex_diagnosis.gui.tabs.gnss_visibility_workflow import (
    GnssVisibilityWorkflowMixin,
)


# Only serializable configuration and a multiprocessing cancellation event
# cross the spawn boundary; no Qt widget or GUI state is passed to workers.
_multipath_process_cancel_event = None
_multipath_process_progress = None

# Measured on a daily 30 s file, the TurboEdit stage takes about 60 % of a
# Multipath run with or without cut-off; Multipath.ProcessFile takes the rest.
TURBOEDIT_PERCENT = 60


def _multipath_stage_progress(progress):
    """Return (TurboEdit, Multipath) callbacks feeding one rising percentage.

    TurboEdit's own 0-99 is scaled to 0-TURBOEDIT_PERCENT and Multipath
    reports TURBOEDIT_PERCENT-99; repeated values at the join are dropped.
    """
    if progress is None:
        return None, None
    last = -1

    def report(percent: int) -> None:
        nonlocal last
        if percent > last:
            last = percent
            progress(percent)

    return (lambda percent: report(percent * TURBOEDIT_PERCENT // 99)), report


def _initialize_multipath_process(cancel_event, progress_array=None) -> None:
    global _multipath_process_cancel_event, _multipath_process_progress
    _multipath_process_cancel_event = cancel_event
    _multipath_process_progress = progress_array


def _run_multipath_file_in_process(
    file_path: str,
    configs: dict[str, TurboEditConfig],
    selected_systems: list[str],
    cutoff_input: int | None,
    date_ranges: list,
    antex_prns: frozenset[str] | None = None,
    progress_index: int | None = None,
) -> str:
    """Execute the unchanged TurboEdit -> Multipath sequence for one RINEX."""
    cancel = _multipath_process_cancel_event
    CycleSlips._throw_if_canceled(cancel)
    array = _multipath_process_progress
    progress = None
    if array is not None and progress_index is not None:
        def progress(percent: int) -> None:
            array[progress_index] = percent
    turboedit_progress, multipath_progress = _multipath_stage_progress(progress)
    try:
        arcs = CycleSlips.RunTurboEdit_OnFile(
            file_path,
            cancel,
            configs,
            selected_systems,
            cutoff_input,
            date_ranges,
            write_output=False,
            collect_cycle_slip_free_arcs=True,
            apply_observation_bounds=False,
            antex_prns=antex_prns,
            progress=turboedit_progress,
        )
        Multipath.ProcessFile(
            file_path,
            cancel,
            configs,
            selected_systems,
            cutoff_input,
            date_ranges,
            arcs if arcs is not None else {},
            antex_prns=antex_prns,
            progress=multipath_progress,
            progress_start=TURBOEDIT_PERCENT,
        )
        # Do not send large epoch/arc arrays back across the process boundary.
        # PDF generation reads the existing per-file reports from disk.
        return "Finished"
    except ProcessingCanceled:
        raise
    except Exception:
        # Match the original sequential per-file error policy.
        return "Error"


class MultipathWorkflowMixin(GnssVisibilityWorkflowMixin):
    """Cycle-slip preprocessing stage for the Multipath module.

    RINEX files are handled sequentially unless Multi-Core is enabled.
    Each file passes through the same TurboEdit -> Multipath sequence,
    without writing a separate Cycle Slip report. In sequential mode its
    ambiguity arcs and results remain cached in the GUI process as before;
    in multi-core mode each spawned worker retains them only long enough to
    write that RINEX file's Multipath reports (avoiding large IPC transfers).
    """

    def _initialize_multipath_workflow(self) -> None:
        self._cancel_event = threading.Event()
        self._is_processing = False

        self._multipath_executor: ThreadPoolExecutor | None = None
        self._multipath_future: Future | None = None
        self._multipath_multicore_enabled = False
        self._multipath_antex_prns: frozenset[str] | None = None
        self._multipath_process_cancel_event = None
        self._multipath_state_lock = threading.Lock()
        self._multipath_status_updates: dict[str, str] = {}
        self._multipath_percent_updates: dict[str, int] = {}
        self._multipath_background_message = ""

        # Internal-only result. Structure:
        # file path -> (constellation, satellite) -> independent clean arcs.
        self.cycle_slip_free_arcs_by_file: dict[
            str,
            dict[tuple[str, str], list[CycleSlipFreeArc]],
        ] = {}
        self.multipath_results_by_file: dict[str, MultipathFileResult] = {}

        self._multipath_timer = QTimer(self)
        self._multipath_timer.setInterval(50)
        self._multipath_timer.timeout.connect(
            self._poll_multipath_processing
        )

        self.import_button.clicked.connect(
            self.ImportMultipathRinexFiles
        )
        self.clear_button.clicked.connect(
            self.clearMultipathFiles_Click
        )
        self.start_button.clicked.connect(
            self.startMultipathProcess_Click
        )
        self.terminate_button.clicked.connect(
            self.terminateMultipathProcess_Click
        )
        self.atx_button.clicked.connect(
            self.selectAtxFile_Click
        )

        self.terminate_button.setEnabled(False)

    def _set_background_state(
        self,
        progress: int | None,
        currentProcess: str | None,
    ) -> None:
        # Multipath intentionally has no execution-time/progress bar yet.
        _ = progress
        if currentProcess is not None:
            with self._multipath_state_lock:
                self._multipath_background_message = currentProcess

    def _clear_other_visibility_tables(self) -> None:
        window = self.window()
        for attributeName in (
            "gnss_visibility_tab",
            "carrier_to_noise_tab",
            "cycle_slip_tab",
        ):
            tab = getattr(window, attributeName, None)
            if tab is not None and hasattr(tab, "file_table"):
                tab.file_table.setRowCount(0)

    def ImportMultipathRinexFiles(self) -> None:
        if self._is_processing:
            return

        self.cycle_slip_free_arcs_by_file.clear()
        self.multipath_results_by_file.clear()
        GnssVisibilityWorkflowMixin.ImportRinexFiles(self)

    def clearMultipathFiles_Click(self) -> None:
        if self._is_processing:
            return

        release_imported_observations(self)
        gVar.importedFilesPaths.clear()
        gVar.allEpochStartsOfFiles.clear()
        self.cycle_slip_free_arcs_by_file.clear()
        self.multipath_results_by_file.clear()
        self.file_table.setRowCount(0)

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
        elif status in ("Canceled", "Skipped"):
            color = QColor("orange")
        else:
            color = QColor("white")
        item.setBackground(color)

    def _set_progress_cell(self, row: int, text: str) -> None:
        item = self.file_table.item(row, 3)
        if item is None:
            item = QTableWidgetItem()
            self.file_table.setItem(row, 3, item)
        item.setText(text)

    def _read_multipath_cutoff(self) -> int | None | bool:
        text = self.cutoff_edit.text().strip()
        if text == "":
            return None

        try:
            cutoffInput = int(text)
        except ValueError:
            cutoffInput = -1

        if cutoffInput < 0:
            QMessageBox.warning(
                self,
                "Invalid Input",
                (
                    "Please enter a valid non-negative integer for the "
                    "cutoff value, or leave it blank to disable the cutoff."
                ),
            )
            return False

        return cutoffInput

    def _collect_multipath_systems(self) -> list[str]:
        selectedSystems: list[str] = []
        for systemName in self.gnss_selector.selected_systems():
            systemCode = self.GetSystemCode(systemName)
            if systemCode:
                selectedSystems.append(systemCode)
        return selectedSystems

    def startMultipathProcess_Click(self) -> None:
        if self._is_processing:
            return

        if not gVar.importedFilesPaths:
            QMessageBox.information(
                self,
                "No Files",
                "Import files first.",
            )
            return

        cutoffValue = self._read_multipath_cutoff()
        if cutoffValue is False:
            return
        cutoffInput = cutoffValue

        selectedSystems = self._collect_multipath_systems()
        if not selectedSystems:
            QMessageBox.warning(
                self,
                "No GNSS Selected",
                "Select at least one GNSS constellation.",
            )
            return

        beidouSelected = any(
            system in ("C2", "C3") for system in selectedSystems
        )
        if beidouSelected and not self.atx_date_ranges:
            QMessageBox.warning(
                self,
                "ANTEX Required",
                (
                    "BDS-2/BDS-3 classification requires a time-valid "
                    "ANTEX file. Select an ANTEX file in the Multipath "
                    "module before processing."
                ),
            )
            return

        userOBStypes = FrequencyData.GetAllFrequencies()
        configs, errors = CycleSlips.ValidateTurboEditConfiguration(
            userOBStypes,
            selectedSystems,
        )
        if errors:
            QMessageBox.warning(
                self,
                "Invalid Multipath Frequency Configuration",
                "\n".join(errors),
            )
            return

        filePaths = list(gVar.importedFilesPaths)
        if not ensure_imported_observations(self, filePaths):
            return
        validFiles: list[str] = []
        rowByFile = {
            filePath: index
            for index, filePath in enumerate(gVar.importedFilesPaths)
        }

        for filePath in filePaths:
            missing = CycleSlips.GetMissingTurboEditObservations(
                filePath,
                configs,
                selectedSystems,
            )
            if not missing:
                validFiles.append(filePath)
                continue

            details: list[str] = []
            for conId, obsTypes in missing.items():
                if any(item.startswith("pair ") for item in obsTypes):
                    details.append(
                        conId + ":\n  " + "\n  ".join(obsTypes)
                    )
                else:
                    details.append(conId + ": " + ", ".join(obsTypes))

            QMessageBox.warning(
                self,
                "Missing RINEX Observations",
                (
                    Path(filePath).name
                    + " will be skipped because the configured "
                    + "dual-frequency code/phase observations are not "
                    + "available in its RINEX header.\n\nMissing:\n"
                    + "\n".join(details)
                ),
            )
            row = rowByFile.get(filePath)
            if row is not None:
                self._set_status_cell(row, "Skipped")

        if not validFiles:
            release_imported_observations(self)
            return

        try:
            # Read this tab's ANTEX once; both processing stages and all
            # spawned workers reuse the same PRN set for O(1) lookups.
            self._multipath_antex_prns = self._load_visibility_antex_prns()
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "ATX Error", str(error))
            release_imported_observations(self)
            return

        self.cycle_slip_free_arcs_by_file.clear()
        self.multipath_results_by_file.clear()
        self._start_multipath_future(
            validFiles,
            configs,
            selectedSystems,
            cutoffInput,
            list(self.atx_date_ranges),
        )

    def _start_multipath_future(
        self,
        filePaths: list[str],
        configs: dict[str, TurboEditConfig],
        selectedSystems: list[str],
        cutoffInput: int | None,
        dateRanges: list,
    ) -> None:
        self._cancel_event.clear()
        self._is_processing = True
        self._multipath_multicore_enabled = self.parallel_checkbox.isChecked()
        # A new run replaces every earlier percentage, skipped files included.
        with self._multipath_state_lock:
            self._multipath_percent_updates.clear()
        for row in range(self.file_table.rowCount()):
            self._set_progress_cell(row, "0%")

        self.start_button.setEnabled(False)
        self.terminate_button.setEnabled(True)
        self.import_button.setEnabled(False)
        self.clear_button.setEnabled(False)
        self.frequency_config_button.setEnabled(False)
        self.atx_button.setEnabled(False)
        self.cutoff_edit.setEnabled(False)
        self.parallel_checkbox.setEnabled(False)
        self.multipath_plot_button.setEnabled(False)
        self.gnss_selector.setEnabled(False)

        self._multipath_executor = ThreadPoolExecutor(max_workers=1)
        self._multipath_future = self._multipath_executor.submit(
            self._run_multipath_worker,
            filePaths,
            configs,
            selectedSystems,
            cutoffInput,
            dateRanges,
        )
        self._multipath_timer.start()

    def _queue_multipath_status(self, filePath: str, status: str) -> None:
        with self._multipath_state_lock:
            self._multipath_status_updates[filePath] = status
            if status == "Finished":
                self._multipath_percent_updates[filePath] = 100

    def _queue_multipath_percent(self, filePath: str, percent: int) -> None:
        """Worker side: keep only the latest percentage of each file."""
        with self._multipath_state_lock:
            self._multipath_percent_updates[filePath] = percent

    def _run_multipath_worker(
        self,
        filePaths: list[str],
        configs: dict[str, TurboEditConfig],
        selectedSystems: list[str],
        cutoffInput: int | None,
        dateRanges: list,
    ) -> None:
        # Use the same navigation preparation as Cycle Slip. It is required
        # for elevation and GLONASS legacy FDMA channel numbers.
        asyncio.run(
            self.EnsureNavigationFilesForImportedFilesAsync(filePaths)
        )

        if self._multipath_multicore_enabled:
            self._run_multipath_parallel_files(
                filePaths, configs, selectedSystems, cutoffInput, dateRanges,
            )
            return

        # Deliberately sequential: finish the current RINEX's clean-arc stage
        # before advancing to the next file. The later multipath computation
        # is inserted immediately after ``arcs`` is produced, preserving this
        # same RINEX-by-RINEX queue.
        for filePath in filePaths:
            CycleSlips._throw_if_canceled(self._cancel_event)
            self._queue_multipath_status(filePath, "Working")
            turboedit_progress, multipath_progress = _multipath_stage_progress(
                lambda percent, path=filePath: self._queue_multipath_percent(path, percent)
            )

            try:
                arcs = CycleSlips.RunTurboEdit_OnFile(
                    filePath,
                    self._cancel_event,
                    configs,
                    selectedSystems,
                    cutoffInput,
                    dateRanges,
                    write_output=False,
                    collect_cycle_slip_free_arcs=True,
                    apply_observation_bounds=False,
                    antex_prns=self._multipath_antex_prns,
                    progress=turboedit_progress,
                )
                if arcs is None:
                    arcs = {}

                with self._multipath_state_lock:
                    self.cycle_slip_free_arcs_by_file[filePath] = arcs

                result = Multipath.ProcessFile(
                    filePath,
                    self._cancel_event,
                    configs,
                    selectedSystems,
                    cutoffInput,
                    dateRanges,
                    arcs,
                    antex_prns=self._multipath_antex_prns,
                    progress=multipath_progress,
                    progress_start=TURBOEDIT_PERCENT,
                )

                with self._multipath_state_lock:
                    self.multipath_results_by_file[filePath] = result

                self._queue_multipath_status(filePath, "Finished")

            except ProcessingCanceled:
                self._queue_multipath_status(filePath, "Canceled")
                raise
            except Exception:
                self._queue_multipath_status(filePath, "Error")

    def _run_multipath_parallel_files(
        self,
        file_paths: list[str],
        configs: dict[str, TurboEditConfig],
        selected_systems: list[str],
        cutoff_input: int | None,
        date_ranges: list,
    ) -> None:
        """Run independent RINEX files after navigation preparation finishes."""
        if not file_paths:
            return

        context = multiprocessing.get_context("spawn")
        process_cancel = ProcessStopFlag(context)
        self._multipath_process_cancel_event = process_cancel
        max_workers = min(
            len(file_paths), max(1, (os.cpu_count() or 1) - 1),
        )
        paths = iter(enumerate(file_paths))
        pending = {}
        # One slot per file; each worker writes its own file's percentage.
        progress = context.RawArray("i", len(file_paths))
        shown = [0] * len(file_paths)
        try:
            CycleSlips._throw_if_canceled(self._cancel_event)
            with ProcessPoolExecutor(
                max_workers=max_workers,
                mp_context=context,
                initializer=_initialize_multipath_process,
                initargs=(process_cancel, progress),
            ) as executor:
                def submit_next() -> bool:
                    if self._cancel_event.is_set():
                        return False
                    try:
                        position, path = next(paths)
                    except StopIteration:
                        return False
                    self._queue_multipath_status(path, "Working")
                    future = executor.submit(
                        _run_multipath_file_in_process,
                        path, configs, selected_systems,
                        cutoff_input, date_ranges,
                        self._multipath_antex_prns, position,
                    )
                    pending[future] = (position, path)
                    return True

                for _ in range(max_workers):
                    if not submit_next():
                        break

                while pending:
                    if self._cancel_event.is_set():
                        raise ProcessingCanceled()
                    done, _ = wait(
                        pending,
                        timeout=0.15,
                        return_when=FIRST_COMPLETED,
                    )
                    for position, path in pending.values():
                        if progress[position] > shown[position]:
                            shown[position] = progress[position]
                            self._queue_multipath_percent(path, shown[position])
                    for future in done:
                        _, path = pending.pop(future)
                        try:
                            status = future.result()
                        except ProcessingCanceled:
                            if self._cancel_event.is_set():
                                raise
                            status = "Canceled"
                        except Exception:
                            status = "Error"
                        self._queue_multipath_status(path, status)
                        submit_next()
        except BaseException:
            process_cancel.set()
            for future in pending:
                future.cancel()
            if self._cancel_event.is_set():
                for _, path in pending.values():
                    self._queue_multipath_status(path, "Canceled")
                for _, path in paths:
                    self._queue_multipath_status(path, "Canceled")
            raise
        finally:
            self._multipath_process_cancel_event = None

    def _apply_multipath_status_updates(self) -> None:
        with self._multipath_state_lock:
            updates = dict(self._multipath_status_updates)
            self._multipath_status_updates.clear()
            percents = dict(self._multipath_percent_updates)
            self._multipath_percent_updates.clear()

        if not updates and not percents:
            return

        rowByFile = {
            filePath: index
            for index, filePath in enumerate(gVar.importedFilesPaths)
        }
        for filePath, status in updates.items():
            row = rowByFile.get(filePath)
            if row is not None and row < self.file_table.rowCount():
                self._set_status_cell(row, status)
        for filePath, percent in percents.items():
            row = rowByFile.get(filePath)
            if row is not None and row < self.file_table.rowCount():
                self._set_progress_cell(row, f"{percent}%")

    def _poll_multipath_processing(self) -> None:
        self._apply_multipath_status_updates()

        if self._multipath_future is None:
            return
        if not self._multipath_future.done():
            return

        future = self._multipath_future
        self._multipath_future = None
        error = future.exception()

        if isinstance(error, ProcessingCanceled):
            for row in range(self.file_table.rowCount()):
                item = self.file_table.item(row, 2)
                if item is not None and item.text() == "Working":
                    self._set_status_cell(row, "Canceled")
        elif error is not None:
            QMessageBox.critical(
                self,
                "Error",
                "Error while processing: " + str(error),
            )

        self._apply_multipath_status_updates()
        self._finish_multipath_processing()

    def _finish_multipath_processing(self) -> None:
        self._multipath_timer.stop()
        release_imported_observations(self)

        if self._multipath_executor is not None:
            self._multipath_executor.shutdown(
                wait=False,
                cancel_futures=False,
            )
            self._multipath_executor = None

        self._is_processing = False
        self.start_button.setEnabled(True)
        self.terminate_button.setEnabled(False)
        self.import_button.setEnabled(True)
        self.clear_button.setEnabled(True)
        self.frequency_config_button.setEnabled(True)
        self.atx_button.setEnabled(True)
        self.cutoff_edit.setEnabled(True)
        self.parallel_checkbox.setEnabled(True)
        self.multipath_plot_button.setEnabled(True)
        self.gnss_selector.setEnabled(True)

    def terminateMultipathProcess_Click(self) -> None:
        if not self._is_processing:
            return

        self._cancel_event.set()
        if self._multipath_process_cancel_event is not None:
            self._multipath_process_cancel_event.set()
        self.terminate_button.setEnabled(False)
