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
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QMessageBox,
    QTableWidgetItem,
)

from rinex_diagnosis.atxProcessor import atxProcessor
from rinex_diagnosis.BasicHandler import ProcessingCanceled, get_special_event_record_count
from rinex_diagnosis.CycleSlips import CycleSlips, ProgressUpdate
from rinex_diagnosis.FrequencyData import FrequencyData
from rinex_diagnosis.FrequencyUtils import FrequencyUtils
from rinex_diagnosis.process_cancel import ProcessStopFlag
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
from rinex_diagnosis.InputDialogForm import InputDialogForm
from rinex_diagnosis.ParseEpochLine import RinexUtils
from rinex_diagnosis.zUtil import zUtil


# The event is supplied only through the spawn-process initializer. Qt
# widgets, callbacks, thread locks and GUI instances never cross the boundary.
_cycle_process_cancel_event = None
# Optional shared integer array with one percentage per submitted file.
_cycle_process_progress = None


def _initialize_cycle_process(cancel_event, progress_array=None) -> None:
    global _cycle_process_cancel_event, _cycle_process_progress
    _cycle_process_cancel_event = cancel_event
    _cycle_process_progress = progress_array


def _run_cycle_file_in_process(
    file_path: str,
    mode: str,
    selected_systems: list[str],
    cutoff_input: int | None,
    date_ranges: list,
    frequencies: dict[str, list[str]],
    turbo_configs: dict | None,
    antex_prns: frozenset[str] | None = None,
    progress_index: int | None = None,
) -> str:
    """Run the unchanged LLI/TurboEdit detector on exactly one RINEX."""
    cancel = _cycle_process_cancel_event
    if cancel is not None and cancel.is_set():
        raise ProcessingCanceled()
    progress = None
    if _cycle_process_progress is not None and progress_index is not None:
        def progress(percent: int) -> None:
            _cycle_process_progress[progress_index] = percent
    try:
        if mode == "lli":
            CycleSlips.RunLLI_OnFile(
                file_path, cancel, frequencies, selected_systems,
                cutoff_input, date_ranges,
                antex_prns=antex_prns,
                progress=progress,
            )
        else:
            CycleSlips.RunTurboEdit_OnFile(
                file_path, cancel, turbo_configs, selected_systems,
                cutoff_input, date_ranges,
                threshold_profile=(
                    "loose" if mode == "turboedit_loose" else "strict"
                ),
                antex_prns=antex_prns,
                progress=progress,
            )
        return "Finished"
    except ProcessingCanceled:
        raise
    except Exception:
        # Preserve the existing CycleSlips.*_Process per-file error policy.
        return "Error"


class CycleSlipWorkflowMixin(GnssVisibilityWorkflowMixin):
    def _initialize_cycle_slip_workflow(self) -> None:
        # Use the same cancellation field name as the inherited navigation
        # preparation routines so LLI cutoff preparation is cancellable too.
        self._cancel_event = threading.Event()
        self._cycle_is_processing = False
        self.userSelectedSys4: list[str] = []

        self._cycle_executor: ThreadPoolExecutor | None = None
        self._cycle_future: Future | None = None
        self._cycle_process_cancel_event = None
        self._cycle_multicore_enabled = False
        self._cycle_antex_prns: frozenset[str] | None = None

        self._cycle_state_lock = threading.Lock()
        self._cycle_status_updates: dict[str, str] = {}
        self._cycle_percent_updates: dict[str, int] = {}
        self._cycle_background_message = ""

        self._cycle_timer = QTimer(self)
        self._cycle_timer.setInterval(50)
        self._cycle_timer.timeout.connect(
            self._poll_cycle_slip_processing
        )

        self.lastSelectedConfigFile = str(
            Path(gVar.UserConfigFolder) / "default.config"
        )

        defaultConfigPath = Path(self.lastSelectedConfigFile)
        if defaultConfigPath.is_file():
            self.frequency_file_label.setText(
                defaultConfigPath.name
            )

        self.import_button.clicked.connect(
            self.ImportRinexFiles
        )
        self.clear_button.clicked.connect(
            self.button11_Click
        )
        self.start_button.clicked.connect(
            self.button14_Click
        )
        self.cancel_button.clicked.connect(
            self.button16_Click
        )
        self.frequency_config_button.clicked.connect(
            self.button9_Click
        )
        self.atx_button.clicked.connect(
            self.selectAtxFile_Click
        )

        self.cancel_button.setEnabled(False)

    def _set_background_state(
        self,
        progress: int | None,
        currentProcess: str | None,
    ) -> None:
        # Navigation preparation is inherited from GNSS Visibility. Cycle
        # Slip has no dedicated progress bar, so keep the text internally.
        _ = progress

        if currentProcess is not None:
            with self._cycle_state_lock:
                self._cycle_background_message = currentProcess

    def selectAtxFile_Click(self) -> None:
        """Select and prepare the ANTEX file for Cycle Slip processing."""
        if self._cycle_is_processing:
            return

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
                atxProcessor().FormatAndReadATX(fileName)
            )
        except Exception as ex:
            QMessageBox.warning(
                self,
                "ATX Error",
                (
                    "Unable to load ANTEX file:\n"
                    + fileName
                    + "\n\n"
                    + str(ex)
                ),
            )
            return

        # Keep this selection local to Cycle Slip instead of overwriting the
        # ANTEX choice of Epoch Availability, GNSS Visibility, or C/N0.
        self.SetAtxSelection(
            fileName,
            formattedPath,
            dateRanges,
        )

    @staticmethod
    def GetSystemCode(systemName: str) -> str:
        if systemName == "GPS":
            return "G"
        if systemName == "GLONASS":
            return "R"
        if systemName == "GALILEO":
            return "E"
        if systemName == "BEIDOU-2":
            return "C2"
        if systemName == "BEIDOU-3":
            return "C3"
        if systemName == "QZSS":
            return "J"
        if systemName == "IRNSS":
            return "I"
        return ""

    def _set_status_cell(
        self,
        row: int,
        status: str,
    ) -> None:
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

    def _clear_other_cycle_tables(self) -> None:
        window = self.window()

        for attributeName in (
            "gnss_visibility_tab",
            "carrier_to_noise_tab",
        ):
            tab = getattr(window, attributeName, None)

            if tab is not None and hasattr(tab, "file_table"):
                tab.file_table.setRowCount(0)

    def ImportRinexFiles(self) -> None:
        if self._cycle_is_processing:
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
        self._clear_other_cycle_tables()

        self.file_table.setRowCount(0)
        gVar.importedFilesPaths.clear()
        gVar.allEpochStartsOfFiles.clear()

        for filePath in files:
            rinexVersion = zUtil.GetRinexVersion(filePath)

            if rinexVersion < 3.0 or rinexVersion >= 5.0:
                continue

            startEpoch = zUtil.GetFirstEpochFromFile(filePath)

            if startEpoch is not None:
                startEpochDisplay = startEpoch.isoformat(sep=" ")
                status = "Waiting"

                if startEpoch not in gVar.allEpochStartsOfFiles:
                    gVar.allEpochStartsOfFiles.append(startEpoch)
            else:
                startEpochDisplay = "N/A - Check File"
                status = "Error"

            row = self.file_table.rowCount()
            self.file_table.insertRow(row)

            self.file_table.setItem(
                row,
                0,
                QTableWidgetItem(Path(filePath).name),
            )
            self.file_table.setItem(
                row,
                1,
                QTableWidgetItem(startEpochDisplay),
            )
            self.file_table.setItem(
                row,
                2,
                QTableWidgetItem(status),
            )

            self._set_status_cell(row, status)
            self._set_progress_cell(row, "0%")
            gVar.importedFilesPaths.append(filePath)

    def button11_Click(self) -> None:
        if self._cycle_is_processing:
            return

        release_imported_observations(self)
        gVar.importedFilesPaths.clear()
        gVar.allEpochStartsOfFiles.clear()
        self.file_table.setRowCount(0)

    def _collect_selected_systems(self) -> list[str]:
        selectedSystems: list[str] = []

        for systemName in self.gnss_selector.selected_systems():
            systemCode = self.GetSystemCode(systemName)

            if systemCode:
                selectedSystems.append(systemCode)

        return selectedSystems

    def _read_cutoff(self) -> int | None | bool:
        text = self.cutoff_edit.text().strip()

        # Blank means no elevation cutoff is applied. Elevation is still
        # calculated and written for every flagged LLI record.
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
                    "Please enter a valid non-negative integer "
                    "for the cutoff value, or leave it blank "
                    "to disable the cutoff."
                ),
            )
            return False

        return cutoffInput

    @staticmethod
    def _has_lli_in_first_epochs(
        filePath, header, frequencies, systems, dateRanges, antex_prns=None,
    ) -> bool:
        """Stream at most ten observation epochs, checking selected phase LLI slots."""
        frequencies = FrequencyUtils.ResolveForHeader(
            frequencies, header, systems, require_available=True,
        )
        phaseIndices = {
            system: [
                index for index, code in enumerate(header.get(system, []))
                if code.removeprefix(system + "_").startswith("L")
                and code.removeprefix(system + "_") in frequencies.get(system, [])
            ]
            for system in systems
        }
        with open(filePath, "r", encoding="utf-8-sig") as reader:
            for line in reader:
                if "END OF HEADER" in line:
                    break
            epochCount = 0
            for line in reader:
                if not line.startswith(">"):
                    continue
                specialCount = get_special_event_record_count(line)
                if specialCount is not None:
                    for _ in range(specialCount):
                        next(reader, None)
                    continue
                epoch = RinexUtils.ParseVisibilityEpoch(line)
                if epoch is None:
                    continue
                epochCount += 1
                for _ in range(epoch.SatelliteCount):
                    dataLine = next(reader, "").rstrip("\r\n")
                    satId = CycleSlips._normalize_satellite_id(dataLine[:3])
                    if satId is None:
                        continue
                    if antex_prns is not None and satId not in antex_prns:
                        continue
                    conId, _ = CycleSlips._resolve_constellation_group_and_block(
                        satId, epoch.EpochDate, dateRanges,
                    )
                    for index in phaseIndices.get(conId, []):
                        lliOffset = 3 + 16 * index + 14
                        # Zero is a populated LLI field, even though it flags no slip.
                        if lliOffset < len(dataLine) and dataLine[lliOffset] in "01234567":
                            return True
                if epochCount >= 10:
                    break
        return False

    def button14_Click(self) -> None:
        if self._cycle_is_processing:
            return

        if not gVar.importedFilesPaths:
            QMessageBox.information(
                self,
                "No Files",
                "Import files first.",
            )
            return

        cutoffValue = self._read_cutoff()
        if cutoffValue is False:
            return
        cutoffInput = cutoffValue

        userOBStypes = FrequencyData.GetAllFrequencies()
        if self.turboedit_radio.isChecked():
            mode = "turboedit_strict"
        elif self.turboedit_loose_radio.isChecked():
            mode = "turboedit_loose"
        else:
            mode = "lli"
        isTurboEdit = mode.startswith("turboedit_")

        # LLI permits phase-only groups; TurboEdit validates complete code/phase groups.
        if mode == "lli":
            try:
                for values in userOBStypes.values():
                    for group in FrequencyUtils.ObservationGroups(values):
                        if not group or any(len(value) != 3 for value in group):
                            raise ValueError("Each alternative must contain three-character "
                                             "observation codes; empty groups are not allowed.")
            except ValueError as error:
                QMessageBox.critical(self, "Invalid Frequencies", str(error))
                return

        self.userSelectedSys4 = self._collect_selected_systems()
        selectedSystems = list(self.userSelectedSys4)
        if not selectedSystems:
            QMessageBox.warning(
                self,
                "No GNSS Selected",
                "Select at least one GNSS constellation.",
            )
            return

        # RINEX observation system code C does not distinguish BDS-2 from
        # BDS-3. A time-valid ANTEX satellite block is therefore mandatory
        # whenever either BeiDou generation is requested.
        beidouSelected = any(
            system in ("C2", "C3")
            for system in selectedSystems
        )
        if beidouSelected and not self.atx_date_ranges:
            QMessageBox.warning(
                self,
                "ANTEX Required",
                (
                    "BDS-2/BDS-3 classification requires a time-valid "
                    "ANTEX file. Select an ANTEX file in the Cycle Slip "
                    "module before processing."
                ),
            )
            return

        filePaths = list(gVar.importedFilesPaths)
        # Use the Cycle Slip module's own ANTEX choice. This prevents a file
        # selected in another tab from silently changing BDS classification.
        dateRanges = list(self.atx_date_ranges)
        if isTurboEdit:
            _, errors = CycleSlips.ValidateTurboEditConfiguration(
                userOBStypes,
                selectedSystems,
            )
            if errors:
                QMessageBox.warning(
                    self,
                    "Invalid TurboEdit Frequency Configuration",
                    "\n".join(errors),
                )
                return

        if not ensure_imported_observations(self, filePaths):
            return

        problems: list[str] = []
        headers = {}
        for filePath in filePaths:
            try:
                header = CycleSlips._read_header_observation_types_only(filePath)
                headers[filePath] = header
            except (OSError, UnicodeError, ValueError) as ex:
                problems.append(Path(filePath).name + ": unable to read RINEX header: " + str(ex))
                continue

            details = []
            for conId in selectedSystems:
                try:
                    FrequencyUtils.ResolveForHeader(
                        userOBStypes, header, [conId], require_available=True,
                    )
                except ValueError as ex:
                    details.append(str(ex))

            if details:
                problems.append(Path(filePath).name + ":\n  " + "\n  ".join(details))

        if problems:
            QMessageBox.warning(
                self,
                "Missing RINEX Observations",
                "Processing was not started. At least one complete observation group for each "
                "selected GNSS must be present in every imported RINEX header."
                "\n\n" + "\n\n".join(problems),
            )
            release_imported_observations(self)
            return

        try:
            # Reuse the membership reader with this tab's own ANTEX selection.
            # Load once for the batch; workers only perform set lookups.
            self._cycle_antex_prns = GnssVisibilityWorkflowMixin._load_visibility_antex_prns(
                self,
            )
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "ATX Error", str(error))
            release_imported_observations(self)
            return

        if mode == "lli":
            eligibleFiles = []
            skippedDetails = []
            rowByFile = {path: row for row, path in enumerate(gVar.importedFilesPaths)}
            for filePath in filePaths:
                try:
                    hasLli = CycleSlipWorkflowMixin._has_lli_in_first_epochs(
                        filePath, headers[filePath], userOBStypes, selectedSystems, dateRanges,
                        self._cycle_antex_prns,
                    )
                    reason = "No available LLI field"
                except (OSError, UnicodeError, ValueError) as ex:
                    hasLli = False
                    reason = "Unable to check LLI fields: " + str(ex)
                if hasLli:
                    eligibleFiles.append(filePath)
                else:
                    skippedDetails.append(Path(filePath).name + ": " + reason)
                    self._set_status_cell(rowByFile[filePath], "Skipped")
            if skippedDetails:
                QMessageBox.warning(
                    self,
                    "LLI Availability",
                    "The following files will not be processed. No populated LLI field "
                    "was found for the selected phase observations in the first 10 "
                    "observation epochs, or the file could not be checked.\n\n"
                    + "\n".join(skippedDetails),
                )
            filePaths = eligibleFiles
            if not filePaths:
                release_imported_observations(self)
                return

        self._start_cycle_slip_future(
            filePaths,
            userOBStypes,
            selectedSystems,
            cutoffInput,
            dateRanges,
            mode,
        )

    def _start_cycle_slip_future(
        self,
        filePaths: list[str],
        userOBStypes: dict[str, list[str]],
        selectedSystems: list[str],
        cutoffInput: int | None,
        dateRanges: list,
        mode: str,
    ) -> None:
        self._cancel_event.clear()
        self._cycle_is_processing = True
        self._cycle_multicore_enabled = self.parallel_checkbox.isChecked()

        # A new run starts every file at 0%, including files that LLI skipped.
        for row in range(self.file_table.rowCount()):
            self._set_progress_cell(row, "0%")

        self.start_button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.import_button.setEnabled(False)
        self.clear_button.setEnabled(False)
        self.frequency_config_button.setEnabled(False)
        self.atx_button.setEnabled(False)
        self.cutoff_edit.setEnabled(False)
        self.parallel_checkbox.setEnabled(False)
        self.lli_radio.setEnabled(False)
        self.turboedit_radio.setEnabled(False)
        self.turboedit_loose_radio.setEnabled(False)

        self._cycle_executor = ThreadPoolExecutor(max_workers=1)
        self._cycle_future = self._cycle_executor.submit(
            self._run_cycle_slip_worker,
            filePaths,
            userOBStypes,
            selectedSystems,
            cutoffInput,
            dateRanges,
            mode,
        )

        self._cycle_timer.start()

    def _queue_cycle_progress(
        self,
        update: ProgressUpdate,
    ) -> None:
        with self._cycle_state_lock:
            self._cycle_status_updates[
                update.FilePath
            ] = update.Status
            # A finished file is complete; errors and cancellations keep the
            # last reported percentage.
            if update.Status == "Finished":
                self._cycle_percent_updates[update.FilePath] = 100

    def _queue_cycle_percent(self, filePath: str, percent: int) -> None:
        with self._cycle_state_lock:
            self._cycle_percent_updates[filePath] = percent

    def _run_cycle_slip_worker(
        self,
        filePaths: list[str],
        userOBStypes: dict[str, list[str]],
        selectedSystems: list[str],
        cutoffInput: int | None,
        dateRanges: list,
        mode: str,
    ) -> None:
        # Navigation is required even when the optional cutoff field is blank.
        # It supplies elevation for every reported event. In addition, when
        # GLONASS is selected, the same-day broadcast file supplies the FDMA
        # channel numbers needed to form legacy G1/G2 combinations. GLONASS
        # G1a/G2a/G3 are fixed-frequency CDMA signals, but keeping one common
        # navigation-preparation path also provides their elevation angles.
        asyncio.run(
            self.EnsureNavigationFilesForImportedFilesAsync(
                filePaths
            )
        )

        if self._cycle_multicore_enabled:
            self._run_cycle_parallel_files(
                filePaths, userOBStypes, selectedSystems,
                cutoffInput, dateRanges, mode,
            )
            return

        if mode.startswith("turboedit_"):
            thresholdProfile = (
                "loose" if mode == "turboedit_loose" else "strict"
            )
            asyncio.run(
                CycleSlips.TurboEdit_Process(
                    filePaths,
                    self._queue_cycle_progress,
                    self._cancel_event,
                    userOBStypes,
                    selectedSystems,
                    cutoffInput,
                    dateRanges,
                    threshold_profile=thresholdProfile,
                    antex_prns=self._cycle_antex_prns,
                    percent=self._queue_cycle_percent,
                )
            )
        else:
            asyncio.run(
                CycleSlips.LLI_Process(
                    filePaths,
                    self._queue_cycle_progress,
                    self._cancel_event,
                    userOBStypes,
                    selectedSystems,
                    cutoffInput,
                    dateRanges,
                    antex_prns=self._cycle_antex_prns,
                    percent=self._queue_cycle_percent,
                )
            )

    def _run_cycle_parallel_files(
        self,
        filePaths: list[str],
        frequencies: dict[str, list[str]],
        systems: list[str],
        cutoff: int | None,
        date_ranges: list,
        mode: str,
    ) -> None:
        """Spawn independent jobs after navigation preparation has finished."""
        if not filePaths:
            return

        turbo_configs = None
        if mode.startswith("turboedit_"):
            turbo_configs, errors = CycleSlips.ValidateTurboEditConfiguration(
                frequencies, systems,
            )
            if errors:
                raise ValueError(" ".join(errors))

        context = multiprocessing.get_context("spawn")
        process_cancel = ProcessStopFlag(context)
        self._cycle_process_cancel_event = process_cancel
        max_workers = min(
            len(filePaths), max(1, (os.cpu_count() or 1) - 1),
        )
        remaining = set(filePaths)
        for file_path in filePaths:
            self._queue_cycle_progress(ProgressUpdate(file_path, "Working"))
        # Children write each file's percentage into a shared integer array
        # indexed by the file's position in filePaths.
        progress = context.RawArray("i", len(filePaths))
        shown = [0] * len(filePaths)
        try:
            if self._cancel_event.is_set():
                raise ProcessingCanceled()
            with ProcessPoolExecutor(
                max_workers=max_workers,
                mp_context=context,
                initializer=_initialize_cycle_process,
                initargs=(process_cancel, progress),
            ) as executor:
                futures = {
                    executor.submit(
                        _run_cycle_file_in_process,
                        path, mode, systems, cutoff, date_ranges,
                        frequencies, turbo_configs,
                        self._cycle_antex_prns,
                        position,
                    ): (position, path)
                    for position, path in enumerate(filePaths)
                }
                pending = set(futures)
                try:
                    while pending:
                        if self._cancel_event.is_set():
                            raise ProcessingCanceled()
                        done, pending = wait(
                            pending, timeout=0.15,
                            return_when=FIRST_COMPLETED,
                        )
                        for future in pending:
                            position, path = futures[future]
                            if progress[position] != shown[position]:
                                shown[position] = progress[position]
                                self._queue_cycle_percent(path, shown[position])
                        for future in done:
                            _, path = futures[future]
                            try:
                                status = future.result()
                            except ProcessingCanceled:
                                raise
                            except Exception:
                                status = "Error"
                            self._queue_cycle_progress(ProgressUpdate(path, status))
                            remaining.discard(path)
                except BaseException:
                    process_cancel.set()
                    for future in pending:
                        future.cancel()
                    raise

            # Reproduce the original batch-level ErrorLog.txt handling once,
            # rather than allowing independent workers to race on one file.
            output_dir = Path(filePaths[0]).parent / "CycleSlip_Output"
            output_dir.mkdir(parents=True, exist_ok=True)
            error_log = output_dir / "ErrorLog.txt"
            if mode == "lli":
                error_log.write_text("", encoding="utf-8")
            elif not error_log.exists():
                error_log.write_text("", encoding="utf-8")
        except ProcessingCanceled:
            for path in remaining:
                self._queue_cycle_progress(ProgressUpdate(path, "Canceled"))
            raise
        finally:
            self._cycle_process_cancel_event = None

    def _apply_cycle_status_updates(self) -> None:
        with self._cycle_state_lock:
            updates = dict(self._cycle_status_updates)
            self._cycle_status_updates.clear()
            percents = dict(self._cycle_percent_updates)
            self._cycle_percent_updates.clear()

        if not updates and not percents:
            return

        rowByFile = {
            filePath: index
            for index, filePath in enumerate(
                gVar.importedFilesPaths
            )
        }

        for filePath, status in updates.items():
            row = rowByFile.get(filePath)

            if row is not None and row < self.file_table.rowCount():
                self._set_status_cell(row, status)

        for filePath, percent in percents.items():
            row = rowByFile.get(filePath)

            if row is not None and row < self.file_table.rowCount():
                self._set_progress_cell(row, f"{percent}%")

    def _poll_cycle_slip_processing(self) -> None:
        self._apply_cycle_status_updates()

        if self._cycle_future is None:
            return

        if not self._cycle_future.done():
            return

        future = self._cycle_future
        self._cycle_future = None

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

        self._apply_cycle_status_updates()
        self._finish_cycle_slip_processing()

    def _finish_cycle_slip_processing(self) -> None:
        self._cycle_timer.stop()
        release_imported_observations(self)

        if self._cycle_executor is not None:
            self._cycle_executor.shutdown(
                wait=False,
                cancel_futures=False,
            )
            self._cycle_executor = None

        self._cycle_is_processing = False

        self.start_button.setEnabled(True)
        self.cancel_button.setEnabled(False)
        self.import_button.setEnabled(True)
        self.clear_button.setEnabled(True)
        self.frequency_config_button.setEnabled(True)
        self.atx_button.setEnabled(True)
        self.cutoff_edit.setEnabled(True)
        self.parallel_checkbox.setEnabled(True)
        self.lli_radio.setEnabled(True)
        self.turboedit_radio.setEnabled(True)
        self.turboedit_loose_radio.setEnabled(True)

    def button16_Click(self) -> None:
        if not self._cycle_is_processing:
            return

        self._cancel_event.set()
        if self._cycle_process_cancel_event is not None:
            self._cycle_process_cancel_event.set()
        self.cancel_button.setEnabled(False)

    def button9_Click(self) -> None:
        if self._cycle_is_processing:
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

            entry = FrequencyUtils.ConfigEntry(trimmed)

            if entry is None:
                updatedLines.append(line)
                continue

            constellation = entry[0]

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
