"""Receiver Clock Jump tab for type-2/type-3 millisecond jump repair."""

from concurrent.futures import FIRST_COMPLETED, CancelledError, ProcessPoolExecutor, wait
from multiprocessing import get_context
import os
from pathlib import Path
from threading import Event

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QMessageBox,
    QPushButton,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from rinex_diagnosis.process_cancel import ProcessStopFlag
from rinex_diagnosis.gui.observation_import import (
    OBSERVATION_FILE_FILTER,
    ensure_imported_observations,
    prepare_imported_observations,
    release_imported_observations,
)
from rinex_diagnosis.ReceiverClockJump import (
    ReceiverClockJumpCancelled,
    ReceiverClockJumpError,
    ReceiverClockJumpResult,
    process_receiver_clock_jumps,
    initialize_receiver_clock_jump_process,
    process_receiver_clock_jump_in_process,
)
from rinex_diagnosis.gui.widgets.file_table import FileTable
from rinex_diagnosis.zUtil import zUtil


class _ReceiverClockJumpWorker(QThread):
    """Process the imported RINEX list outside the GUI thread."""

    file_started = Signal(int)
    file_progress = Signal(int, int)
    file_processed = Signal(int, object)
    file_failed = Signal(int, str)

    def __init__(
        self,
        paths: list[str],
        parent: QWidget,
    ) -> None:
        super().__init__(parent)
        self.paths = tuple(paths)
        self.cancel = Event()

    def run(self) -> None:
        for index, filename in enumerate(self.paths):
            if self.cancel.is_set():
                break

            self.file_started.emit(index)
            try:
                result = process_receiver_clock_jumps(
                    filename,
                    self.cancel,
                    progress=lambda percent, row=index: self.file_progress.emit(row, percent),
                )
            except ReceiverClockJumpCancelled:
                break
            except (ReceiverClockJumpError, OSError, ValueError) as exc:
                self.file_failed.emit(index, str(exc))
            else:
                self.file_processed.emit(index, result)


class _ReceiverClockJumpParallelWorker(_ReceiverClockJumpWorker):
    """Dispatch each RINEX independently using cross-platform spawn workers."""

    def __init__(self, paths: list[str], parent: QWidget) -> None:
        super().__init__(paths, parent)
        self._context = get_context("spawn")
        # Unlike threading.Event, this flag is shared with spawned workers.
        # Pass it via the initializer, not as a per-job argument.
        self.cancel = ProcessStopFlag(self._context)

    def run(self) -> None:
        max_workers = min(
            len(self.paths),
            max(1, (os.cpu_count() or 1) - 1),
        )
        next_index = 0
        pending = {}
        reported = set()
        # Children write each file's percentage into its own slot.
        progress = self._context.RawArray("i", len(self.paths))
        shown = [0] * len(self.paths)

        try:
            with ProcessPoolExecutor(
                max_workers=max_workers,
                mp_context=self._context,
                initializer=initialize_receiver_clock_jump_process,
                initargs=(self.cancel, progress),
            ) as executor:
                while (next_index < len(self.paths) or pending) and not self.cancel.is_set():
                    # Limit outstanding jobs to the process count. This also
                    # makes the Working... state correspond to dispatched jobs.
                    while (
                        next_index < len(self.paths)
                        and len(pending) < max_workers
                        and not self.cancel.is_set()
                    ):
                        future = executor.submit(
                            process_receiver_clock_jump_in_process,
                            self.paths[next_index],
                            next_index,
                        )
                        pending[future] = next_index
                        self.file_started.emit(next_index)
                        next_index += 1

                    if not pending:
                        break

                    finished, _ = wait(
                        tuple(pending),
                        timeout=0.2,
                        return_when=FIRST_COMPLETED,
                    )
                    for index in pending.values():
                        if progress[index] > shown[index]:
                            shown[index] = progress[index]
                            self.file_progress.emit(index, shown[index])
                    for future in finished:
                        index = pending.pop(future)
                        if self.cancel.is_set():
                            continue
                        try:
                            result = future.result()
                        except (CancelledError, ReceiverClockJumpCancelled):
                            self.cancel.set()
                            break
                        except (ReceiverClockJumpError, OSError, ValueError) as exc:
                            reported.add(index)
                            self.file_failed.emit(index, str(exc))
                        except Exception as exc:
                            # Includes unexpected worker crashes and broken pools.
                            reported.add(index)
                            self.file_failed.emit(index, f"Worker failed: {exc}")
                        else:
                            reported.add(index)
                            self.file_processed.emit(index, result)

                if self.cancel.is_set():
                    for future in pending:
                        future.cancel()
        except Exception as exc:
            if not self.cancel.is_set():
                for index in range(len(self.paths)):
                    if index not in reported:
                        self.file_failed.emit(index, f"Multi-core processing failed: {exc}")


class ReceiverClockJumpTab(QWidget):
    """Minimal GUI for type-2/type-3 receiver clock-jump detection/repair."""

    DETECTED_STATUS = (
        "receiver clock jump with pseudorange jumpy & phase smooth "
        "detected (fixed)"
    )

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self.imported_files: list[str] = []
        self._worker: _ReceiverClockJumpWorker | None = None

        root_layout = QHBoxLayout(self)

        left_panel = QWidget()
        left_panel.setFixedWidth(205)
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

        self.parallel_checkbox = QCheckBox("Multi-Core Processing")
        self.parallel_checkbox.setChecked(False)
        left_layout.addWidget(self.parallel_checkbox)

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
        left_layout.addStretch()

        self.file_table = FileTable(["File Name", "Start Epoch", "Status", "Progress"])
        self.file_table.setColumnWidth(0, 250)
        self.file_table.setColumnWidth(1, 160)
        table_header = self.file_table.horizontalHeader()
        table_header.setStretchLastSection(False)
        table_header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.file_table.setColumnWidth(3, 80)

        root_layout.addWidget(left_panel)
        root_layout.addWidget(self.file_table, 1)

        self.import_button.clicked.connect(self.import_observation_files)
        self.clear_button.clicked.connect(self.clear_list)
        self.start_button.clicked.connect(self.start_process)
        self.terminate_button.clicked.connect(self.terminate_process)
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._stop_before_exit)

    def import_observation_files(self) -> None:
        if self._worker is not None:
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

        known = {str(Path(path).resolve()) for path in self.imported_files}
        for selected in files:
            path = Path(selected)
            normalized = str(path.resolve())
            if normalized in known or not path.is_file():
                continue

            try:
                version = zUtil.GetRinexVersion(normalized)
            except Exception:
                version = 0.0
            if version < 3.0 or version >= 5.0:
                QMessageBox.warning(
                    self,
                    "Unsupported RINEX",
                    f"{path.name} is not a plain RINEX 3.xx/4.xx observation file.",
                )
                continue

            first_epoch = zUtil.GetFirstEpochFromFile(normalized)
            start_text = (
                first_epoch.strftime("%Y-%m-%d %H:%M:%S")
                if first_epoch is not None
                else "N/A"
            )

            known.add(normalized)
            self.imported_files.append(normalized)
            row = self.file_table.rowCount()
            self.file_table.insertRow(row)

            file_item = QTableWidgetItem(path.name)
            file_item.setToolTip(normalized)
            self.file_table.setItem(row, 0, file_item)
            self.file_table.setItem(row, 1, QTableWidgetItem(start_text))
            self.file_table.setItem(row, 2, QTableWidgetItem("Waiting"))
            self._set_progress(row, 0)

        self.start_button.setEnabled(bool(self.imported_files))

    def clear_list(self) -> None:
        if self._worker is not None:
            return
        release_imported_observations(self)
        self.imported_files.clear()
        self.file_table.setRowCount(0)
        self.start_button.setEnabled(False)
        self.terminate_button.setEnabled(False)

    def start_process(self) -> None:
        if not self.imported_files or self._worker is not None:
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
        self.start_button.setEnabled(False)
        self.terminate_button.setEnabled(True)
        self.parallel_checkbox.setEnabled(False)

        worker_class = (
            _ReceiverClockJumpParallelWorker
            if self.parallel_checkbox.isChecked()
            else _ReceiverClockJumpWorker
        )
        worker = worker_class(self.imported_files, self)
        self._worker = worker
        worker.file_started.connect(self._on_file_started)
        worker.file_progress.connect(self._set_progress)
        worker.file_processed.connect(self._on_file_processed)
        worker.file_failed.connect(self._on_file_failed)
        worker.finished.connect(self._on_worker_finished)
        worker.start()

    def terminate_process(self) -> None:
        if self._worker is None:
            return
        self._worker.cancel.set()
        self.terminate_button.setEnabled(False)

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

    def _on_file_processed(
        self,
        row: int,
        result: ReceiverClockJumpResult,
    ) -> None:
        self._set_progress(row, 100)
        item = self.file_table.item(row, 2)
        if item is None:
            return

        if result.events:
            item.setText(self.DETECTED_STATUS)
            details = [
                f"Detected jumps: {len(result.events)}",
                "Cumulative jump: "
                f"{result.events[-1].cumulative_ms:+d} ms",
            ]
            if result.output_path is not None:
                details.append(f"Fixed RINEX: {result.output_path}")
            if result.log_path is not None:
                details.append(f"Jump epoch log: {result.log_path}")
        else:
            item.setText("No receiver clock jump with pseudorange jumpy & phase smooth detected")
            details = ["No type-2/type-3 millisecond receiver clock jump detected."]

        if result.detection_pairs:
            details.append("Detection pairs: " + "; ".join(result.detection_pairs))
        item.setToolTip("\n".join(details))

    def _on_file_failed(self, row: int, message: str) -> None:
        item = self.file_table.item(row, 2)
        if item is not None:
            item.setText("File Error")
            item.setToolTip(message)

    def _on_worker_finished(self) -> None:
        worker = self._worker
        canceled = worker is not None and worker.cancel.is_set()
        if worker is not None:
            worker.wait()
            worker.deleteLater()
        self._worker = None
        release_imported_observations(self)

        if canceled:
            for row in range(self.file_table.rowCount()):
                item = self.file_table.item(row, 2)
                if item is not None and item.text() in {"Waiting", "Working..."}:
                    item.setText("Canceled")

        self.import_button.setEnabled(True)
        self.clear_button.setEnabled(True)
        self.start_button.setEnabled(bool(self.imported_files))
        self.terminate_button.setEnabled(False)
        self.parallel_checkbox.setEnabled(True)

    def _stop_before_exit(self) -> None:
        if self._worker is not None:
            self._worker.cancel.set()
            self._worker.wait()
        release_imported_observations(self)
