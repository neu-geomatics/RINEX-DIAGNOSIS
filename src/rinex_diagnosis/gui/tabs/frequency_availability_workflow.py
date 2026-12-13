import asyncio
import multiprocessing
import os
import threading
from concurrent.futures import (
    CancelledError,
    Future,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
)
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QFileDialog,
    QMessageBox,
    QTableWidgetItem,
)

from rinex_diagnosis.atxProcessor import atxProcessor
from rinex_diagnosis.BasicHandler import ProcessingCanceled
from rinex_diagnosis.process_cancel import ProcessStopFlag
from rinex_diagnosis.gui.observation_import import (
    ensure_imported_observations,
    release_imported_observations,
)
from rinex_diagnosis.gui.tabs.epoch_availability_cutoff import (
    EpochAvailabilityNavigationResult,
    ensure_epoch_availability_navigation_files,
)
from rinex_diagnosis.gui.tabs.frequency_availability_process_worker import (
    FrequencyAvailabilityProcessConfig,
    initialize_frequency_availability_process_worker,
    process_frequency_availability_file_in_process,
)
from rinex_diagnosis.gui.tabs.frequency_availability_rinex3 import (
    FrequencyAvailabilityCancelled,
)
from rinex_diagnosis.gVar import gVar  # noqa: F401


@dataclass
class ListViewItemData:
    FileName: str = ""
    Progress: str = ""
    Status: str = ""
    RinexVersion: str = ""


class FrequencyAvailabilityWorkflowMixin:
    def _initialize_frequency_availability_workflow(self) -> None:
        self.resultsSaved = False
        self.processDone = False

        self.importedObservationFiles: list[str] = []
        self.userSelectedSys1: list[str] = []
        self.availabilityOutput: list[str] = []
        self.missingOutput: list[str] = []

        self._processing_executor: (
            ThreadPoolExecutor
            | ProcessPoolExecutor
            | None
        ) = None

        self._processing_futures: list[
            tuple[
                int,
                str,
                Future[
                    tuple[
                        list[str] | None,
                        list[str] | None,
                    ]
                ],
            ]
        ] = []

        self._completed_future_indices: set[int] = set()

        self._processing_manager = None
        self._process_progress_state = None
        self._process_status_state = None

        self._navigation_executor: ThreadPoolExecutor | None = None
        self._navigation_future: (
            Future[EpochAvailabilityNavigationResult] | None
        ) = None
        self._processing_phase = "idle"
        self._processing_max_workers = 1

        self._cancel_requested = False
        self._thread_cancel_event = threading.Event()
        self._process_cancel_event = None
        self._cancel_event = self._thread_cancel_event

        self._processing_timer = QTimer(self)
        self._processing_timer.setInterval(50)
        self._processing_timer.timeout.connect(
            self._poll_frequency_availability_tasks
        )

    def selectAtxFile_Click(self) -> None:
        fileName, _ = QFileDialog.getOpenFileName(
            self,
            "Select ANTEX File",
            "",
            "ANTEX files (*.atx *.ATX);;All files (*)",
        )

        if not fileName:
            return

        try:
            formattedPath, dateRanges = (
                atxProcessor().FormatAndReadATX(
                    fileName
                )
            )

        except Exception as ex:
            QMessageBox.warning(
                self,
                "ATX Error",
                "Unable to load ANTEX file:\n"
                + fileName
                + "\n\n"
                + str(ex),
            )
            return

        self.SetAtxSelection(
            fileName,
            formattedPath,
            dateRanges,
        )

    @staticmethod
    def _GetRinexVersion(filePath: str) -> float:
        try:
            with open(
                filePath,
                "r",
                encoding="utf-8-sig",
            ) as file:
                firstLine = file.readline().rstrip(
                    "\r\n"
                )

            if (
                not firstLine.strip()
                or "RINEX VERSION / TYPE"
                not in firstLine
            ):
                return 0.0

            parts = firstLine.split()

            if len(parts) > 0:
                try:
                    return float(parts[0])
                except ValueError:
                    return 0.0

            return 0.0

        except Exception:
            return 0.0

    def CreateListViewItemData(
        self,
        file: str,
        rinexVersion: float,
    ) -> ListViewItemData:
        formattedRinexVersion = f"{rinexVersion:.2f}"

        return ListViewItemData(
            FileName=Path(file).name,
            RinexVersion=formattedRinexVersion,
            Progress="0%",
            Status="Waiting...",
        )

    def AddListViewItem(
        self,
        itemData: ListViewItemData,
    ) -> None:
        row = self.file_table.rowCount()
        self.file_table.insertRow(row)

        values = (
            itemData.FileName,
            itemData.RinexVersion,
            "",
            "",
            itemData.Progress,
            itemData.Status,
        )

        for column, value in enumerate(values):
            self.file_table.setItem(
                row,
                column,
                QTableWidgetItem(value),
            )

        statusItem = self.file_table.item(
            row,
            5,
        )
        statusItem.setBackground(
            QColor("tomato")
        )

    def ClearListButton_Click(self) -> None:
        if self._processing_phase != "idle":
            return

        release_imported_observations(self)
        self.importedObservationFiles.clear()
        self.file_table.setRowCount(0)
        self.availabilityOutput.clear()
        self.missingOutput.clear()
        self.save_button.setEnabled(False)

    def startProcess_Click(self) -> None:
        if self._processing_phase != "idle":
            return

        if self.file_table.rowCount() == 0:
            QMessageBox.information(
                self,
                "Rinex Diagnosis",
                (
                    "No files imported, in order to process, "
                    "import observation files first"
                ),
            )
            return

        if len(self.atx_date_ranges) == 0:
            QMessageBox.information(
                self,
                "Rinex Diagnosis",
                (
                    "ATX data not loaded. Select a valid ANTEX .atx "
                    "file before processing."
                ),
            )
            return

        cutoffCheckbox = getattr(
            self,
            "cutoff_checkbox",
            None,
        )
        self._processing_cutoff_enabled = (
            cutoffCheckbox is not None
            and cutoffCheckbox.isChecked()
        )
        self._processing_cutoff_input = 0

        if self._processing_cutoff_enabled:
            try:
                self._processing_cutoff_input = int(
                    self.cutoff_edit.text()
                )
            except ValueError:
                QMessageBox.warning(
                    self,
                    "Input Error",
                    (
                        "Invalid cutoff value. Please enter "
                        "a valid integer."
                    ),
                )
                return

        if not ensure_imported_observations(self, self.importedObservationFiles):
            return

        self._cancel_requested = False
        self._thread_cancel_event.clear()
        self._process_cancel_event = None
        self._cancel_event = self._thread_cancel_event

        self.start_button.setEnabled(False)
        self.import_button.setEnabled(False)
        self.clear_button.setEnabled(False)
        self.atx_button.setEnabled(False)

        if hasattr(self, "terminate_button"):
            self.terminate_button.setEnabled(True)

        # Original C# clears availabilityOutput here, but not missingOutput.
        self.availabilityOutput.clear()

        for itemName in self.gnss_selector.selected_systems():
            if itemName == "GPS":
                self.userSelectedSys1.append("G")
            elif itemName == "GLONASS":
                self.userSelectedSys1.append("R")
            elif itemName == "GALILEO":
                self.userSelectedSys1.append("E")
            elif itemName == "BEIDOU-2":
                self.userSelectedSys1.append("C2")
            elif itemName == "BEIDOU-3":
                self.userSelectedSys1.append("C3")
            elif itemName == "QZSS":
                self.userSelectedSys1.append("J")
            elif itemName == "IRNSS":
                self.userSelectedSys1.append("I")

        hostProcessorCount = os.cpu_count() or 1
        maxSemaphoreConcurrent = 4

        if self.parallel_checkbox.isChecked():
            maxSemaphoreConcurrent = hostProcessorCount - 1
        else:
            maxSemaphoreConcurrent = 1

        if maxSemaphoreConcurrent < 1:
            maxSemaphoreConcurrent = 1

        self._processing_max_workers = maxSemaphoreConcurrent
        self._processing_epochs_only = (
            self.epochs_only_radio.isChecked()
        )
        self._processing_epochs_frequencies = (
            self.epochs_frequencies_radio.isChecked()
        )

        self._completed_future_indices.clear()
        self._processing_futures.clear()

        if self._processing_cutoff_enabled:
            self._processing_phase = "navigation"
            self._navigation_executor = ThreadPoolExecutor(
                max_workers=1
            )
            self._navigation_future = (
                self._navigation_executor.submit(
                    self._prepare_epoch_availability_navigation
                )
            )
        else:
            self._processing_phase = "files"
            self._start_frequency_availability_workers()

        self._processing_timer.start()

    def _prepare_epoch_availability_navigation(
        self,
    ) -> EpochAvailabilityNavigationResult:
        return asyncio.run(
            ensure_epoch_availability_navigation_files(
                list(self.importedObservationFiles),
                self._thread_cancel_event,
            )
        )

    def _start_frequency_availability_workers(self) -> None:
        maxSemaphoreConcurrent = self._processing_max_workers

        # A single worker processes files sequentially on a background thread.
        # With multiple workers, frequency/cut-off scans use processes for
        # CPU-heavy observation and orbit/elevation calculations.
        useProcessPool = (
            maxSemaphoreConcurrent > 1
            and (
                self._processing_epochs_frequencies
                or self._processing_cutoff_enabled
            )
        )

        if useProcessPool:
            context = multiprocessing.get_context(
                "spawn"
            )

            self._process_cancel_event = ProcessStopFlag(context)

            self._processing_manager = (
                context.Manager()
            )
            self._process_progress_state = (
                self._processing_manager.dict()
            )
            self._process_status_state = (
                self._processing_manager.dict()
            )

            config = FrequencyAvailabilityProcessConfig(
                dateRanges=list(
                    self.atx_date_ranges
                ),
                blockSpecificFrequencies=(
                    self.blockSpecificFrequencies
                ),
                allSpecificFrequenciesyConstellation=(
                    self.allSpecificFrequenciesyConstellation
                ),
                userSelectedSys1=list(
                    self.userSelectedSys1
                ),
                epochsOnly=(
                    self._processing_epochs_only
                ),
                epochsFrequencies=(
                    self._processing_epochs_frequencies
                ),
                cutoffEnabled=(
                    self._processing_cutoff_enabled
                ),
                cutoffInput=(
                    self._processing_cutoff_input
                ),
            )

            self._processing_executor = ProcessPoolExecutor(
                max_workers=maxSemaphoreConcurrent,
                mp_context=context,
                initializer=(
                    initialize_frequency_availability_process_worker
                ),
                initargs=(
                    config,
                    self._process_progress_state,
                    self._process_status_state,
                    self._process_cancel_event,
                ),
            )

            for FileIndex, currentRNXFile in enumerate(
                self.importedObservationFiles
            ):
                self.UpdateStatus(
                    FileIndex,
                    "Working...",
                    "",
                    "",
                )

                future = self._processing_executor.submit(
                    process_frequency_availability_file_in_process,
                    currentRNXFile,
                    FileIndex,
                )

                self._processing_futures.append(
                    (
                        FileIndex,
                        currentRNXFile,
                        future,
                    )
                )

        else:
            self._processing_executor = ThreadPoolExecutor(
                max_workers=maxSemaphoreConcurrent
            )

            for FileIndex, currentRNXFile in enumerate(
                self.importedObservationFiles
            ):
                future = self._processing_executor.submit(
                    self._process_frequency_availability_file,
                    currentRNXFile,
                    FileIndex,
                )

                self._processing_futures.append(
                    (
                        FileIndex,
                        currentRNXFile,
                        future,
                    )
                )

    def _process_frequency_availability_file(
        self,
        currentRNXFile: str,
        FileIndex: int,
    ) -> tuple[list[str] | None, list[str] | None]:
        results: tuple[
            list[str] | None,
            list[str] | None,
        ] = (
            [],
            [],
        )

        rinexVersion = self._GetRinexVersion(
            currentRNXFile
        )

        if 3.0 <= rinexVersion < 5.0:
            try:
                if self.HasNullCharacters(
                    currentRNXFile
                ):
                    self.UpdateStatus(
                        FileIndex,
                        "File Error",
                        "",
                        "",
                    )
                else:
                    results = self.ProcessRinex3(
                        currentRNXFile,
                        FileIndex,
                    )

            except FrequencyAvailabilityCancelled:
                self.UpdateStatus(
                    FileIndex,
                    "Canceled",
                    "",
                    "",
                )
                return [], []

            except Exception:
                self.UpdateStatus(
                    FileIndex,
                    "File Error",
                    "",
                    "",
                )

        return results

    def terminateProcess_Click(self) -> None:
        if (
            self._processing_executor is None
            and self._navigation_executor is None
        ):
            return

        self._cancel_requested = True
        self._thread_cancel_event.set()

        if self._process_cancel_event is not None:
            self._process_cancel_event.set()

        if hasattr(self, "terminate_button"):
            self.terminate_button.setEnabled(False)

        if (
            self._navigation_future is not None
            and not self._navigation_future.done()
        ):
            self._navigation_future.cancel()

        for FileIndex, _, future in self._processing_futures:
            if future.done():
                continue

            if future.cancel():
                self.UpdateStatus(
                    FileIndex,
                    "Canceled",
                    "",
                    "",
                )

    def _finish_navigation_phase_without_processing(
        self,
        canceled: bool,
    ) -> None:
        self._processing_timer.stop()

        if canceled:
            for FileIndex in range(
                len(self.importedObservationFiles)
            ):
                statusItem = self.file_table.item(
                    FileIndex,
                    5,
                )

                if (
                    statusItem is not None
                    and statusItem.text() in (
                        "Waiting...",
                        "Working...",
                    )
                ):
                    self.UpdateStatus(
                        FileIndex,
                        "Canceled",
                        "",
                        "",
                    )

        if self._navigation_executor is not None:
            self._navigation_executor.shutdown(
                wait=False,
                cancel_futures=True,
            )
            self._navigation_executor = None

        self._navigation_future = None
        self._processing_phase = "idle"
        release_imported_observations(self)

        self.start_button.setEnabled(True)
        self.import_button.setEnabled(True)
        self.clear_button.setEnabled(True)
        self.atx_button.setEnabled(True)

        if hasattr(self, "terminate_button"):
            self.terminate_button.setEnabled(False)

        self.save_button.setEnabled(False)
        self.processDone = False
        self.userSelectedSys1.clear()
        self._cancel_event = self._thread_cancel_event

        for attributeName in (
            "_processing_epochs_only",
            "_processing_epochs_frequencies",
            "_processing_cutoff_enabled",
            "_processing_cutoff_input",
        ):
            if hasattr(self, attributeName):
                delattr(self, attributeName)

    def _poll_process_state(self) -> None:
        if self._process_progress_state is not None:
            for key, progress in list(
                self._process_progress_state.items()
            ):
                self.UpdateProgress(
                    int(key),
                    int(progress),
                )

        if self._process_status_state is not None:
            for key, values in list(
                self._process_status_state.items()
            ):
                status, availability, duration = values

                self.UpdateStatus(
                    int(key),
                    status,
                    availability,
                    duration,
                )

    def _poll_frequency_availability_tasks(self) -> None:
        if self._processing_phase == "navigation":
            future = self._navigation_future

            if future is None or not future.done():
                return

            try:
                navigationResult = future.result()

            except (
                CancelledError,
                ProcessingCanceled,
                FrequencyAvailabilityCancelled,
            ):
                self._cancel_requested = True
                self._finish_navigation_phase_without_processing(
                    canceled=True
                )
                return

            except Exception as ex:
                for FileIndex in range(
                    len(self.importedObservationFiles)
                ):
                    self.UpdateStatus(
                        FileIndex,
                        "File Error",
                        "",
                        "",
                    )

                QMessageBox.critical(
                    self,
                    "Rinex Diagnosis",
                    (
                        "Unexpected navigation error: "
                        + str(ex)
                    ),
                )
                self._finish_navigation_phase_without_processing(
                    canceled=False
                )
                return

            if self._navigation_executor is not None:
                self._navigation_executor.shutdown(
                    wait=False
                )
                self._navigation_executor = None

            self._navigation_future = None

            if navigationResult.FailedDownloads:
                details = "\n".join(
                    (
                        result.FileName
                        + ": "
                        + result.ErrorMessage
                    )
                    for result in (
                        navigationResult.FailedDownloads[:5]
                    )
                )

                QMessageBox.warning(
                    self,
                    "Navigation Download",
                    (
                        "Some navigation files could not be "
                        "downloaded.\n\n"
                        + details
                    ),
                )

            if self._cancel_requested:
                self._finish_navigation_phase_without_processing(
                    canceled=True
                )
                return

            self._processing_phase = "files"
            self._start_frequency_availability_workers()
            return

        self._poll_process_state()

        allDone = True

        for FileIndex, currentRNXFile, future in self._processing_futures:
            if not future.done():
                allDone = False
                continue

            if FileIndex in self._completed_future_indices:
                continue

            self._completed_future_indices.add(FileIndex)

            if self.autoscroll_checkbox.isChecked():
                targetIndex = (
                    self.importedObservationFiles.index(currentRNXFile)
                    + 10
                )

                if targetIndex < self.file_table.rowCount():
                    item = self.file_table.item(
                        targetIndex,
                        0,
                    )

                    if item is not None:
                        self.file_table.scrollToItem(
                            item
                        )

        if not allDone:
            return

        self._processing_timer.stop()
        self._poll_process_state()

        resultLists: list[
            tuple[
                list[str] | None,
                list[str] | None,
            ]
        ] = []

        for FileIndex, _, future in self._processing_futures:
            try:
                resultLists.append(
                    future.result()
                )
            except CancelledError:
                self.UpdateStatus(
                    FileIndex,
                    "Canceled",
                    "",
                    "",
                )
                resultLists.append(([], []))
            except FrequencyAvailabilityCancelled:
                self.UpdateStatus(
                    FileIndex,
                    "Canceled",
                    "",
                    "",
                )
                resultLists.append(([], []))
            except Exception:
                self.UpdateStatus(
                    FileIndex,
                    "File Error",
                    "",
                    "",
                )
                resultLists.append(([], []))

        if self._cancel_requested:
            for FileIndex, _, _ in self._processing_futures:
                statusItem = self.file_table.item(
                    FileIndex,
                    5,
                )

                if statusItem is not None and statusItem.text() in (
                    "Waiting...",
                    "Working...",
                ):
                    self.UpdateStatus(
                        FileIndex,
                        "Canceled",
                        "",
                        "",
                    )

            self.availabilityOutput.clear()
            self.save_button.setEnabled(False)
            self.processDone = False
        else:
            self.availabilityOutput.append(
                "Rinex Diagnosis v"
                + self._AppVersionInfoForTab()
                + " Frequency Availability File###"
            )
            self.availabilityOutput.append(
                "### Reserved ###"
            )
            self.availabilityOutput.append(
                "### Reserved ###"
            )

            self.missingOutput.append(
                "Rinex Diagnosis v"
                + self._AppVersionInfoForTab()
                + " Missing Frequencies File"
            )
            self.missingOutput.append(
                "### Reserved ###"
            )
            self.missingOutput.append(
                "### Reserved ###"
            )

            for list1, list2 in resultLists:
                if list1 is None or list2 is None:
                    raise TypeError(
                        "ProcessRinex3 returned a null output list."
                    )

                self.availabilityOutput.extend(
                    list1
                )
                self.missingOutput.extend(
                    list2
                )

        if self._processing_executor is not None:
            self._processing_executor.shutdown(
                wait=False
            )
            self._processing_executor = None

        if self._processing_manager is not None:
            self._processing_manager.shutdown()
            self._processing_manager = None

        self._process_progress_state = None
        self._process_status_state = None
        self._process_cancel_event = None
        self._navigation_future = None
        self._processing_phase = "idle"
        release_imported_observations(self)

        if self._navigation_executor is not None:
            self._navigation_executor.shutdown(
                wait=False,
                cancel_futures=True,
            )
            self._navigation_executor = None

        self.start_button.setEnabled(True)
        self.import_button.setEnabled(True)
        self.clear_button.setEnabled(True)
        self.atx_button.setEnabled(True)

        if hasattr(self, "terminate_button"):
            self.terminate_button.setEnabled(False)

        if not self._cancel_requested:
            self.save_button.setEnabled(True)
            self.processDone = True

        self.userSelectedSys1.clear()
        self._cancel_event = self._thread_cancel_event

        if hasattr(
            self,
            "_processing_epochs_only",
        ):
            del self._processing_epochs_only

        if hasattr(
            self,
            "_processing_epochs_frequencies",
        ):
            del self._processing_epochs_frequencies

        if hasattr(
            self,
            "_processing_cutoff_enabled",
        ):
            del self._processing_cutoff_enabled

        if hasattr(
            self,
            "_processing_cutoff_input",
        ):
            del self._processing_cutoff_input

    def _AppVersionInfoForTab(self) -> str:
        window = self.window()

        if hasattr(
            window,
            "AppVersionInfo",
        ):
            return window.AppVersionInfo()

        return "1.0.0.0"

    def saveResults_Click(self) -> None:
        fileName, _ = QFileDialog.getSaveFileName(
            self,
            "Save Results",
            "",
            "Text Files (*.txt)",
        )

        if fileName:
            if Path(fileName).suffix == "":
                fileName += ".txt"

            with open(
                fileName,
                "w",
                encoding="utf-8",
                newline="\n",
            ) as file:
                for line in self.availabilityOutput:
                    file.write(
                        line + "\n"
                    )

            if len(self.missingOutput) > 3:
                with open(
                    fileName + "_Missing.txt",
                    "w",
                    encoding="utf-8",
                    newline="\n",
                ) as file:
                    for line in self.missingOutput:
                        file.write(
                            line + "\n"
                        )

            QMessageBox.information(
                self,
                "Rinex Diagnosis",
                "Files Saved",
            )

        else:
            print(
                "File saving was canceled."
            )

        self.resultsSaved = True

    def maxParallelFileInfo(self) -> None:
        QMessageBox.warning(
            self,
            "Caution",
            (
                "This option will likely cause very high CPU usage "
                "when scanning Epochs+Frequencies.\n\n"
                "If you are performing other tasks simultaneously, "
                "avoid selecting this option."
            ),
        )
