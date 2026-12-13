"""ROTI job orchestration; worker threads never manipulate Qt widgets."""

import math
import multiprocessing
import threading
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, ThreadPoolExecutor, wait
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QMessageBox, QTableWidgetItem

from rinex_diagnosis.BasicHandler import ProcessingCanceled
from rinex_diagnosis.CycleSlips import CycleSlips
from rinex_diagnosis.DopplerROTI import (
    check_doppler_availability,
    process_doppler_file,
    validate_doppler_configuration,
)
from rinex_diagnosis.FrequencyUtils import FrequencyUtils
from rinex_diagnosis.process_cancel import ProcessStopFlag
from rinex_diagnosis.gui.observation_import import (
    ensure_imported_observations,
    release_imported_observations,
)
from rinex_diagnosis.ROTI import (
    generate_roti_plots,
    initialize_roti_process,
    latest_workbook_path_for,
    process_doppler_in_process,
    process_roti_file,
    process_roti_in_process,
)


class RotiProcessingMixin:
    def _initialize_roti_processing(self) -> None:
        self._roti_executor = None
        self._roti_future = None
        self._roti_state_lock = threading.Lock()
        self._roti_updates = {}
        self._roti_percent_updates: dict[str, int] = {}
        self._roti_errors = []
        self.roti_results_by_file = {}
        self._roti_job_kind = ""
        self._roti_antex_prns: frozenset[str] | None = None
        self._roti_timer = QTimer(self)
        self._roti_timer.setInterval(50)
        self._roti_timer.timeout.connect(self._poll_roti_job)
        self.start_button.clicked.connect(self.startRotiProcess_Click)
        self.doppler_start_button.clicked.connect(self.startDopplerProcess_Click)
        self.roti_plot_button.clicked.connect(self.generateRotiPlots_Click)

    def _read_roti_window(self) -> float | None:
        try:
            window = float(self.moving_window_edit.text().strip())
        except ValueError:
            window = math.nan
        if not math.isfinite(window) or window <= 0:
            QMessageBox.warning(
                self,
                "Invalid Moving Window",
                "Enter a positive Moving window (min), for example 5 or 2.5.",
            )
            return None
        return window

    def startRotiProcess_Click(self) -> None:
        self._start_roti_processing("phase")

    def startDopplerProcess_Click(self) -> None:
        self._start_roti_processing("doppler")

    def _start_roti_processing(self, method: str) -> None:
        if self._is_processing:
            return
        if not self.imported_files:
            QMessageBox.information(self, "No Files", "Import files first.")
            return
        cutoff = self._read_roti_cutoff()
        if cutoff is False:
            return
        window = self._read_roti_window()
        if window is None:
            return
        systems = self._collect_roti_systems()
        if not systems:
            QMessageBox.warning(self, "No GNSS Selected", "Select at least one GNSS constellation.")
            return
        try:
            config_path = self.lastSelectedConfigFile
            if not config_path or not Path(config_path).is_file():
                raise ValueError("Select an existing Frequency Config File.")
            frequencies = FrequencyUtils.LoadFrequenciesFromFile(config_path)
            if method == "doppler":
                doppler_configs = validate_doppler_configuration(frequencies, systems)
            else:
                _, errors = CycleSlips.ValidateTurboEditConfiguration(frequencies, systems)
                if errors:
                    raise ValueError("\n".join(errors))
            ranges = list(self.atx_date_ranges)
            if any(system in systems for system in ("C2", "C3")) and not ranges:
                raise ValueError(
                    "BeiDou processing requires time-valid ANTEX date ranges. "
                    "Select an ATX File in ROTI."
                )
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "Invalid ROTI Configuration", str(error))
            return
        try:
            # Read this tab's ANTEX once per batch. Both algorithms and all
            # spawned workers reuse the resulting set for O(1) PRN lookups.
            self._roti_antex_prns = self._load_visibility_antex_prns()
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "ATX Error", str(error))
            return
        if not ensure_imported_observations(self, self.imported_files):
            return
        paths = list(self.imported_files)
        if method == "doppler":
            problems = []
            eligible_paths = []
            for row, path in enumerate(paths):
                try:
                    check_doppler_availability(
                        path, doppler_configs, ranges, self._roti_antex_prns,
                    )
                except ValueError as error:
                    problems.append(Path(path).name + ":\n" + str(error))
                    self._set_status_cell(row, "Skipped")
                except (OSError, UnicodeError) as error:
                    problems.append(Path(path).name + ": unable to read RINEX observations: " + str(error))
                    self._set_status_cell(row, "Skipped")
                else:
                    eligible_paths.append(path)
            if problems:
                QMessageBox.warning(
                    self, "Doppler Observations",
                    "The following files will be skipped:\n\n" + "\n\n".join(problems),
                )
            paths = eligible_paths
            if not paths:
                release_imported_observations(self)
                return
        workers = self._roti_worker_count(len(paths))
        self.roti_results_by_file.clear()
        self.roti_navigation_by_file.clear()
        for row, path in enumerate(self.imported_files):
            if path in paths:
                self._set_status_cell(row, "Waiting")
        self._start_roti_job(
            "process",
            self._run_roti_jobs,
            paths,
            frequencies,
            systems,
            cutoff,
            window,
            ranges,
            workers,
            method,
        )

    def _set_progress_cell(self, row: int, text: str) -> None:
        item = self.file_table.item(row, 3)
        if item is None:
            item = QTableWidgetItem()
            self.file_table.setItem(row, 3, item)
        item.setText(text)

    def _start_roti_job(self, kind, function, *args) -> None:
        self._cancel_event.clear()
        self._roti_job_kind = kind
        if kind == "process":
            # A new run replaces every earlier percentage, skipped files included.
            for row in range(self.file_table.rowCount()):
                self._set_progress_cell(row, "0%")
        with self._roti_state_lock:
            self._roti_updates.clear()
            self._roti_percent_updates.clear()
            self._roti_errors.clear()
        self._set_roti_processing_state(True)
        self._roti_executor = ThreadPoolExecutor(max_workers=1)
        self._roti_future = self._roti_executor.submit(function, *args)
        self._roti_timer.start()

    def _queue_roti_update(self, path, status, output=None, error=None) -> None:
        with self._roti_state_lock:
            self._roti_updates[path] = (status, output)
            if status == "Finished":
                self._roti_percent_updates[path] = 100
            if error is not None:
                self._roti_errors.append(Path(path).name + ": " + str(error))

    def _queue_roti_percent(self, path, percent) -> None:
        """Worker-thread side: keep only the latest percentage of each file."""
        with self._roti_state_lock:
            self._roti_percent_updates[path] = percent

    def _run_roti_jobs(
        self, paths, frequencies, systems, cutoff, window, ranges, workers, method="phase"
    ):
        if workers > 1 and len(paths) > 1:
            self._run_roti_parallel(
                paths, frequencies, systems, cutoff, window, ranges, workers, method
            )
            return
        for path in paths:
            CycleSlips._throw_if_canceled(self._cancel_event)
            self._queue_roti_update(path, "Working")
            try:
                process = process_doppler_file if method == "doppler" else process_roti_file
                output = process(
                    path,
                    frequencies,
                    systems,
                    cutoff,
                    window,
                    ranges,
                    self._cancel_event,
                    antex_prns=self._roti_antex_prns,
                    progress=lambda percent, path=path: self._queue_roti_percent(path, percent),
                )
                self._queue_roti_update(path, "Finished", output)
            except ProcessingCanceled:
                raise
            except Exception as error:
                self._queue_roti_update(path, "Error", error=error)

    def _run_roti_parallel(
        self, paths, frequencies, systems, cutoff, window, ranges, workers, method="phase"
    ):
        context = multiprocessing.get_context("spawn")
        process_cancel = ProcessStopFlag(context)
        navigation_lock = context.Lock()
        # One slot per file; each worker writes its own file's percentage.
        progress = context.RawArray("i", len(paths))
        shown = [0] * len(paths)
        self._roti_process_cancel_event = process_cancel
        if self._cancel_event.is_set():
            process_cancel.set()
        try:
            with ProcessPoolExecutor(
                max_workers=min(workers, len(paths)),
                mp_context=context,
                initializer=initialize_roti_process,
                initargs=(process_cancel, navigation_lock, progress),
            ) as executor:
                process = (
                    process_doppler_in_process if method == "doppler" else process_roti_in_process
                )
                pending = {}
                try:
                    for position, path in enumerate(paths):
                        CycleSlips._throw_if_canceled(self._cancel_event)
                        self._queue_roti_update(path, "Working")
                        future = executor.submit(
                            process, path, frequencies, systems, cutoff, window, ranges,
                            self._roti_antex_prns, position,
                        )
                        pending[future] = (position, path)
                    while pending:
                        CycleSlips._throw_if_canceled(self._cancel_event)
                        done, _ = wait(pending, timeout=0.15, return_when=FIRST_COMPLETED)
                        for position, path in pending.values():
                            percent = progress[position]
                            if percent > shown[position]:
                                shown[position] = percent
                                self._queue_roti_percent(path, percent)
                        for future in done:
                            _, path = pending.pop(future)
                            try:
                                output = future.result()
                                self._queue_roti_update(path, "Finished", output)
                            except ProcessingCanceled:
                                raise
                            except Exception as error:
                                self._queue_roti_update(path, "Error", error=error)
                except BaseException:
                    process_cancel.set()
                    for future in pending:
                        future.cancel()
                    raise
        finally:
            self._roti_process_cancel_event = None

    def generateRotiPlots_Click(self) -> None:
        if self._is_processing:
            return
        rows = sorted({index.row() for index in self.file_table.selectionModel().selectedRows()})
        paths = [self.imported_files[row] for row in rows if row < len(self.imported_files)]
        if not paths:
            QMessageBox.information(self, "ROTI", "Select a processed RINEX in the file list.")
            return
        systems = self._collect_roti_systems()
        if not systems:
            QMessageBox.warning(self, "No GNSS Selected", "Select at least one GNSS constellation.")
            return
        self._start_roti_job("plot", self._run_roti_plots, paths, systems)

    def _run_roti_plots(self, paths, systems):
        for path in paths:
            CycleSlips._throw_if_canceled(self._cancel_event)
            try:
                output = self.roti_results_by_file.get(path)
                if not output or not Path(output).is_file():
                    output = str(latest_workbook_path_for(path))
                generate_roti_plots(output, systems, self._cancel_event)
            except ProcessingCanceled:
                raise
            except Exception as error:
                self._queue_roti_update(path, "Error", error=error)

    def _poll_roti_job(self) -> None:
        future = self._roti_future
        finished = future is not None and future.done()
        with self._roti_state_lock:
            updates = dict(self._roti_updates)
            self._roti_updates.clear()
            percents = dict(self._roti_percent_updates)
            self._roti_percent_updates.clear()
        for path, (status, output) in updates.items():
            if self._roti_job_kind == "process" and path in self.imported_files:
                self._set_status_cell(self.imported_files.index(path), status)
            if output is not None:
                self.roti_results_by_file[path] = output
        if self._roti_job_kind == "process":
            for path, percent in percents.items():
                if path in self.imported_files:
                    self._set_progress_cell(self.imported_files.index(path), f"{percent}%")
        if not finished:
            return
        error = future.exception()
        self._roti_future = None
        self._roti_timer.stop()
        self._roti_executor.shutdown(wait=False)
        self._roti_executor = None
        if self._roti_job_kind == "process":
            release_imported_observations(self)
        self._set_roti_processing_state(False)
        if isinstance(error, ProcessingCanceled) or self._cancel_event.is_set():
            if self._roti_job_kind == "process":
                for row in range(self.file_table.rowCount()):
                    if self.file_table.item(row, 2).text() in ("Working", "Waiting"):
                        self._set_status_cell(row, "Canceled")
            return
        with self._roti_state_lock:
            errors = list(self._roti_errors)
        if error is not None:
            errors.append(str(error))
            if self._roti_job_kind == "process":
                for row in range(self.file_table.rowCount()):
                    if self.file_table.item(row, 2).text() in ("Working", "Waiting"):
                        self._set_status_cell(row, "Error")
        if errors:
            QMessageBox.warning(
                self, "ROTI", "Some files could not be completed:\n\n" + "\n".join(errors)
            )
        else:
            message = (
                "ROTI workbooks created in ROTI_Output."
                if self._roti_job_kind == "process"
                else "ROTI plots created in ROTI_Output/plots."
            )
            QMessageBox.information(self, "ROTI", message)
