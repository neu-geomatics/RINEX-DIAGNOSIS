from pathlib import Path

from PySide6.QtWidgets import (
    QAbstractItemView,
    QGridLayout,
    QCheckBox,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from rinex_diagnosis.gui.tabs.gnss_visibility_workflow import (
    GnssVisibilityWorkflowMixin,
)
from rinex_diagnosis.gui.widgets.file_table import FileTable
from rinex_diagnosis.gui.widgets.gnss_selector import GnssSelector


class GnssVisibilityTab(
    GnssVisibilityWorkflowMixin,
    QWidget,
):
    def __init__(
        self,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)

        self.atx_source_path: str | None = None
        self.atx_formatted_path: str | None = None
        self.atx_date_ranges: list = []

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

        self.clear_button = QPushButton(
            "Clear List"
        )
        self.clear_button.setMinimumHeight(55)

        file_buttons.addWidget(self.import_button)
        file_buttons.addWidget(self.clear_button)

        left_layout.addLayout(file_buttons)

        atx_layout = QHBoxLayout()

        atx_label = QLabel("ATX File")
        self.atx_file = QLineEdit()
        self.atx_file.setReadOnly(True)

        self.atx_button = QPushButton("...")
        self.atx_button.setFixedWidth(30)

        atx_layout.addWidget(atx_label)
        atx_layout.addWidget(self.atx_file)
        atx_layout.addWidget(self.atx_button)

        left_layout.addLayout(atx_layout)

        scan_group = QGroupBox("Scan Options")
        self.scan_layout = QGridLayout(scan_group)

        self.prn_only_radio = QRadioButton(
            "PRN-Only"
        )
        self.prn_only_radio.setChecked(True)

        self.prn_cutoff_radio = QRadioButton(
            "PRN + Cutoff"
        )

        self.frequency_radio = QRadioButton(
            "Frequency Based"
        )

        self.frequency_cutoff_radio = QRadioButton(
            "Frequency Based + Cutoff"
        )

        self.cutoff_edit = QLineEdit("20")
        self.cutoff_edit.setFixedWidth(45)
        self.cutoff_edit.setVisible(False)

        self.scan_layout.addWidget(
            self.prn_only_radio,
            0,
            0,
        )

        self.scan_layout.addWidget(
            self.prn_cutoff_radio,
            1,
            0,
        )

        self.scan_layout.addWidget(
            self.frequency_radio,
            2,
            0,
        )

        self.scan_layout.addWidget(
            self.frequency_cutoff_radio,
            3,
            0,
        )

        self.scan_layout.setColumnStretch(
            0,
            1,
        )

        left_layout.addWidget(scan_group)

        self.visibility_multicore_checkbox = QCheckBox("Multi-Core Processing")
        self.visibility_multicore_checkbox.setChecked(False)
        left_layout.addWidget(self.visibility_multicore_checkbox)

        self.frequency_group = QGroupBox(
            "Frequency Config"
        )
        self.frequency_group.setEnabled(False)

        frequency_layout = QVBoxLayout(
            self.frequency_group
        )

        self.frequency_config_button = QPushButton(
            "Frequency Config File"
        )

        self.frequency_file_label = QLabel(
            "default.config"
        )

        frequency_layout.addWidget(
            self.frequency_config_button
        )

        frequency_layout.addWidget(
            self.frequency_file_label
        )

        left_layout.addWidget(
            self.frequency_group
        )

        self.visibility_plot_button = QPushButton(
            "Generate plots of the\nselected RINEX"
        )
        self.visibility_plot_button.setMinimumHeight(54)
        left_layout.addWidget(
            self.visibility_plot_button
        )

        action_row = QHBoxLayout()

        self.start_button = QPushButton(
            "START\nPROCESS"
        )
        self.start_button.setMinimumHeight(42)

        self.terminate_button = QPushButton(
            "Terminate\nProcess"
        )
        self.terminate_button.setMinimumHeight(42)
        self.terminate_button.setEnabled(False)

        action_row.addWidget(self.start_button)
        action_row.addWidget(self.terminate_button)

        left_layout.addLayout(action_row)
        left_layout.addStretch()

        self.file_table = FileTable(
            [
                "File Name",
                "Start Epoch",
                "Status",
                "Progress",
            ]
        )
        self.file_table.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
        )
        table_header = self.file_table.horizontalHeader()
        table_header.setStretchLastSection(False)
        table_header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.file_table.setColumnWidth(3, 80)

        root_layout.addWidget(left_panel)
        root_layout.addWidget(
            self.file_table,
            1,
        )

        self.prn_only_radio.toggled.connect(
            self._update_scan_option_ui
        )
        self.prn_cutoff_radio.toggled.connect(
            self._update_scan_option_ui
        )
        self.frequency_radio.toggled.connect(
            self._update_scan_option_ui
        )
        self.frequency_cutoff_radio.toggled.connect(
            self._update_scan_option_ui
        )

        self._update_scan_option_ui()
        self._initialize_gnss_visibility_workflow()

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

    def _update_scan_option_ui(self) -> None:
        frequencyMode = (
            self.frequency_radio.isChecked()
            or self.frequency_cutoff_radio.isChecked()
        )

        self.frequency_group.setEnabled(
            frequencyMode
        )

        if self.prn_cutoff_radio.isChecked():
            self.scan_layout.addWidget(
                self.cutoff_edit,
                1,
                1,
            )
            self.cutoff_edit.setVisible(True)

        elif self.frequency_cutoff_radio.isChecked():
            self.scan_layout.addWidget(
                self.cutoff_edit,
                3,
                1,
            )
            self.cutoff_edit.setVisible(True)

        else:
            self.cutoff_edit.setVisible(False)
