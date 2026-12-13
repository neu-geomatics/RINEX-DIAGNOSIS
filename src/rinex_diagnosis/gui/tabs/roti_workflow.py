"""ROTI inputs, navigation preparation, processing, plotting, and cancellation."""

import os
import threading
from datetime import datetime
from pathlib import Path

from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QTableWidgetItem

from rinex_diagnosis.gui.observation_import import (
    OBSERVATION_FILE_FILTER,
    prepare_imported_observations,
    release_imported_observations,
)
from rinex_diagnosis.gui.tabs.gnss_visibility_workflow import (
    GnssVisibilityWorkflowMixin,
)
from rinex_diagnosis.gui.tabs.roti_navigation import (
    RotiNavigationContext,
    prepare_roti_navigation_async,
)
from rinex_diagnosis.gui.tabs.roti_processing import RotiProcessingMixin
from rinex_diagnosis.zUtil import zUtil


class RotiWorkflowMixin(RotiProcessingMixin, GnssVisibilityWorkflowMixin):
    def _initialize_roti_workflow(self) -> None:
        self._cancel_event = threading.Event()
        self._roti_process_cancel_event = None
        self._is_processing = False
        # ROTI owns its inputs; imports and clears must not affect other tabs.
        self.imported_files: list[str] = []
        self.all_epoch_starts: list[datetime] = []
        self.roti_navigation_by_file: dict[str, RotiNavigationContext] = {}

        self.import_button.clicked.connect(self.ImportRotiRinexFiles)
        self.clear_button.clicked.connect(self.clearRotiFiles_Click)
        self.atx_button.clicked.connect(self.selectAtxFile_Click)
        self.frequency_config_button.clicked.connect(
            self.configureRotiFrequencies_Click
        )
        self.terminate_button.clicked.connect(self.terminateRotiProcess_Click)
        self._initialize_roti_processing()
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._stop_roti_before_exit)

    def ImportRotiRinexFiles(self) -> None:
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

        self.file_table.setRowCount(0)
        self.imported_files.clear()
        self.all_epoch_starts.clear()
        self.roti_navigation_by_file.clear()
        self.roti_results_by_file.clear()

        # Match the existing modules' parsing and status behavior, while
        # keeping file order and epoch metadata local to this ROTI instance.
        for file_path in files:
            version = zUtil.GetRinexVersion(file_path)
            if version < 3.0 or version >= 5.0:
                continue

            start_epoch = zUtil.GetFirstEpochFromFile(file_path)
            if start_epoch is not None:
                epoch_display = start_epoch.strftime("%Y-%m-%d %H:%M:%S")
                status = "Waiting"
                if start_epoch not in self.all_epoch_starts:
                    self.all_epoch_starts.append(start_epoch)
            else:
                epoch_display = "N/A - Check File"
                status = "Error"

            row = self.file_table.rowCount()
            self.file_table.insertRow(row)
            self.file_table.setItem(row, 0, QTableWidgetItem(Path(file_path).name))
            self.file_table.setItem(row, 1, QTableWidgetItem(epoch_display))
            self._set_status_cell(row, status)
            self._set_progress_cell(row, "0%")
            self.imported_files.append(file_path)

    def clearRotiFiles_Click(self) -> None:
        if self._is_processing:
            return
        release_imported_observations(self)
        self.imported_files.clear()
        self.all_epoch_starts.clear()
        self.roti_navigation_by_file.clear()
        self.roti_results_by_file.clear()
        self.file_table.setRowCount(0)

    async def PrepareRotiNavigationAsync(
        self, *, date_ranges=None, progress=None
    ) -> dict[str, RotiNavigationContext]:
        """Standalone navigation helper, also available independently of processing."""
        self.roti_navigation_by_file.clear()
        cutoff = self._read_roti_cutoff()
        if cutoff is False:
            raise ValueError("Invalid ROTI Cut-Off input.")
        ranges = list(self.atx_date_ranges if date_ranges is None else date_ranges)
        contexts = await prepare_roti_navigation_async(
            list(self.imported_files), self._collect_roti_systems(), cutoff,
            cancel_event=self._cancel_event, date_ranges=ranges, progress=progress,
        )
        self.roti_navigation_by_file = contexts
        return contexts

    def configureRotiFrequencies_Click(self) -> None:
        if self._is_processing:
            return
        # Same dialog, config-file persistence, and FrequencyData update as
        # GNSS Visibility/Cycle Slip; ROTI algorithm rules are deferred.
        super().button6_Click()

    def _collect_roti_systems(self) -> list[str]:
        return [
            code
            for name in self.gnss_selector.selected_systems()
            if (code := self.GetSystemCode(name))
        ]

    def _read_roti_cutoff(self) -> int | None | bool:
        """Match Multipath: blank disables cutoff, invalid input returns False."""
        text = self.cutoff_edit.text().strip()
        if not text:
            return None
        try:
            cutoff = int(text)
        except ValueError:
            cutoff = -1
        if cutoff < 0:
            QMessageBox.warning(
                self,
                "Invalid Input",
                "Please enter a valid non-negative integer for the "
                "cutoff value, or leave it blank to disable the cutoff.",
            )
            return False
        return cutoff

    def _roti_worker_count(self, file_count: int) -> int:
        """Read the checkbox using Multipath's per-file CPU reservation policy."""
        if file_count <= 0:
            return 0
        if not self.parallel_checkbox.isChecked():
            return 1
        return min(file_count, max(1, (os.cpu_count() or 1) - 1))

    def _set_roti_processing_state(self, processing: bool) -> None:
        """Apply the existing input-lock/termination states for a future job."""
        self._is_processing = processing
        for widget in (
            self.gnss_selector,
            self.import_button,
            self.clear_button,
            self.atx_file,
            self.atx_button,
            self.frequency_config_button,
            self.cutoff_edit,
            self.moving_window_edit,
            self.parallel_checkbox,
            self.start_button,
            self.doppler_start_button,
            self.roti_plot_button,
        ):
            widget.setEnabled(not processing)
        self.terminate_button.setEnabled(processing)

    def terminateRotiProcess_Click(self) -> None:
        """Request cooperative cancellation, matching Multipath's stop action."""
        if not self._is_processing:
            return
        self._cancel_event.set()
        if self._roti_process_cancel_event is not None:
            self._roti_process_cancel_event.set()
        self.terminate_button.setEnabled(False)

    def _stop_roti_before_exit(self) -> None:
        self._cancel_event.set()
        if self._roti_process_cancel_event is not None:
            self._roti_process_cancel_event.set()
        if self._roti_executor is not None:
            self._roti_executor.shutdown(wait=True)
        self._roti_timer.stop()
        release_imported_observations(self)
