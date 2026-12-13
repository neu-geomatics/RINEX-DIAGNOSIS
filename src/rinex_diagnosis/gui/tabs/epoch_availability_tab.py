from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from rinex_diagnosis.gui.observation_import import (
    OBSERVATION_FILE_FILTER,
    prepare_imported_observations,
    release_imported_observations,
)
from rinex_diagnosis.gui.tabs.frequency_availability_rinex3 import (
    FrequencyAvailabilityRinex3Mixin,
)
from rinex_diagnosis.gui.tabs.frequency_availability_shared import (
    FrequencyAvailabilitySharedMixin,
)
from rinex_diagnosis.gui.tabs.frequency_availability_workflow import (
    FrequencyAvailabilityWorkflowMixin,
)
from rinex_diagnosis.gui.widgets.file_table import FileTable
from rinex_diagnosis.gui.widgets.gnss_selector import GnssSelector


class EpochAvailabilityTab(
    FrequencyAvailabilityWorkflowMixin,
    FrequencyAvailabilityRinex3Mixin,
    FrequencyAvailabilitySharedMixin,
    QWidget,
):
    progress_requested = Signal(int, int)
    status_requested = Signal(int, str, str, str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self._initialize_frequency_availability_workflow()

        self.atx_source_path: str | None = None
        self.atx_formatted_path: str | None = None
        self.atx_date_ranges: list = []

        self.blockSpecificFrequencies: dict[
            str,
            list[str],
        ] = {}

        self.allSpecificFrequenciesyConstellation: dict[
            str,
            set[str],
        ] = {}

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

        atx_label = QLabel("ATX File(s)")
        self.atx_file = QLineEdit()
        self.atx_file.setReadOnly(True)

        self.atx_button = QPushButton("...")
        self.atx_button.setFixedWidth(30)

        atx_layout.addWidget(atx_label)
        atx_layout.addWidget(self.atx_file)
        atx_layout.addWidget(self.atx_button)

        left_layout.addLayout(atx_layout)

        options_group = QGroupBox("Options")
        options_layout = QVBoxLayout(options_group)

        self.epochs_only_radio = QRadioButton("Epochs Only")
        self.epochs_only_radio.setChecked(True)

        self.epochs_frequencies_radio = QRadioButton(
            "Epochs + Frequencies"
        )

        self.autoscroll_checkbox = QCheckBox("AutoScroll")
        self.autoscroll_checkbox.setChecked(True)

        parallel_layout = QHBoxLayout()

        self.parallel_checkbox = QCheckBox(
            "Multi-Core Processing"
        )
        self.parallel_help_button = QPushButton("?")
        self.parallel_help_button.setFixedWidth(30)

        parallel_layout.addWidget(self.parallel_checkbox)
        parallel_layout.addWidget(self.parallel_help_button)

        cutoff_layout = QHBoxLayout()

        self.cutoff_checkbox = QCheckBox("Cut-off")
        self.cutoff_edit = QLineEdit("5")
        self.cutoff_edit.setFixedWidth(45)
        self.cutoff_edit.setVisible(False)

        cutoff_layout.addWidget(self.cutoff_checkbox)
        cutoff_layout.addStretch()
        cutoff_layout.addWidget(self.cutoff_edit)

        options_layout.addWidget(self.epochs_only_radio)
        options_layout.addWidget(self.epochs_frequencies_radio)
        options_layout.addLayout(cutoff_layout)
        options_layout.addWidget(self.autoscroll_checkbox)
        options_layout.addLayout(parallel_layout)

        left_layout.addWidget(options_group)

        process_buttons = QHBoxLayout()

        self.start_button = QPushButton("START\nPROCESS")
        self.start_button.setMinimumHeight(42)

        self.save_button = QPushButton("Save Results")
        self.save_button.setMinimumHeight(42)
        self.save_button.setEnabled(False)

        process_buttons.addWidget(self.start_button)
        process_buttons.addWidget(self.save_button)

        left_layout.addLayout(process_buttons)

        self.terminate_button = QPushButton(
            "Terminate Process"
        )
        self.terminate_button.setMinimumHeight(34)
        self.terminate_button.setEnabled(False)
        left_layout.addWidget(self.terminate_button)

        left_layout.addStretch()

        self.file_table = FileTable(
            [
                "File Name",
                "Rinex Version",
                "Epoch Availability",
                "Obs. Duration",
                "Progress",
                "Status",
            ]
        )

        root_layout.addWidget(left_panel)
        root_layout.addWidget(self.file_table, 1)

        self.progress_requested.connect(
            self._apply_progress
        )
        self.status_requested.connect(
            self._apply_status
        )

        self.import_button.clicked.connect(
            self.importButton_Click
        )
        self.clear_button.clicked.connect(
            self.ClearListButton_Click
        )
        self.start_button.clicked.connect(
            self.startProcess_Click
        )
        self.save_button.clicked.connect(
            self.saveResults_Click
        )
        self.terminate_button.clicked.connect(
            self.terminateProcess_Click
        )
        self.parallel_help_button.clicked.connect(
            self.maxParallelFileInfo
        )
        self.cutoff_checkbox.toggled.connect(
            self._update_cutoff_ui
        )
        self.atx_button.clicked.connect(
            self.selectAtxFile_Click
        )

        self._update_cutoff_ui()

    def SetAtxSelection(
        self,
        sourcePath: str | None,
        formattedPath: str | None,
        dateRanges: list,
    ) -> None:
        self.atx_source_path = sourcePath
        self.atx_formatted_path = formattedPath
        self.atx_date_ranges = list(
            dateRanges or []
        )

        displayPath = sourcePath or formattedPath or ""

        self.atx_file.setText(
            Path(displayPath).name
            if displayPath
            else ""
        )
        self.atx_file.setToolTip(
            displayPath
        )

    def _update_cutoff_ui(self) -> None:
        self.cutoff_edit.setVisible(
            self.cutoff_checkbox.isChecked()
        )

    def UpdateProgress(
        self,
        itemIndex: int,
        progress: int,
    ) -> None:
        self.progress_requested.emit(
            itemIndex,
            progress,
        )

    def UpdateStatus(
        self,
        itemIndex: int,
        status: str,
        availability: str,
        duration: str,
    ) -> None:
        self.status_requested.emit(
            itemIndex,
            status,
            availability,
            duration,
        )

    def _apply_progress(
        self,
        itemIndex: int,
        progress: int,
    ) -> None:
        FrequencyAvailabilitySharedMixin.UpdateProgress(
            self,
            itemIndex,
            progress,
        )

    def _apply_status(
        self,
        itemIndex: int,
        status: str,
        availability: str,
        duration: str,
    ) -> None:
        FrequencyAvailabilitySharedMixin.UpdateStatus(
            self,
            itemIndex,
            status,
            availability,
            duration,
        )

    def importButton_Click(self) -> None:
        if self._processing_phase != "idle":
            return

        fileNames, _ = QFileDialog.getOpenFileNames(
            self,
            "Import RINEX Observation Files",
            "",
            OBSERVATION_FILE_FILTER,
        )

        if not fileNames:
            return

        release_imported_observations(self)
        fileNames = prepare_imported_observations(self, fileNames)
        self.availabilityOutput.clear()
        self.missingOutput.clear()
        self.save_button.setEnabled(False)
        self.start_button.setEnabled(False)
        self.importedObservationFiles.clear()
        self.file_table.setRowCount(0)

        for dialogSelectedFile in fileNames:
            path = Path(dialogSelectedFile)

            try:
                if path.stat().st_size <= 0:
                    continue
            except OSError:
                continue

            rinexVersion = self._GetRinexVersion(
                dialogSelectedFile
            )

            # RINEX 2 is intentionally not supported in this Python port.
            if not (3.0 <= rinexVersion < 5.0):
                continue

            itemData = self.CreateListViewItemData(
                dialogSelectedFile,
                rinexVersion,
            )

            self.AddListViewItem(itemData)
            self.importedObservationFiles.append(
                dialogSelectedFile
            )

        # The original C# re-enables Start after a successful file-dialog
        # selection even when all selected files were subsequently skipped.
        self.start_button.setEnabled(True)
