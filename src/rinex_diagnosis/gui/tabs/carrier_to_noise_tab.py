from pathlib import Path

from PySide6.QtWidgets import (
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

from rinex_diagnosis.gui.tabs.carrier_to_noise_workflow import (
    CarrierToNoiseWorkflowMixin,
)
from rinex_diagnosis.gui.widgets.file_table import FileTable
from rinex_diagnosis.gui.widgets.gnss_selector import GnssSelector


class CarrierToNoiseTab(
    CarrierToNoiseWorkflowMixin,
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

        self.import_button = QPushButton("Import\nObservation Files")
        self.import_button.setMinimumHeight(55)

        self.clear_button = QPushButton("Clear List")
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

        output_group = QGroupBox("Output Type")
        output_layout = QHBoxLayout(output_group)

        self.xlsx_radio = QRadioButton("XLSX")
        self.txt_radio = QRadioButton("TXT")
        self.txt_radio.setChecked(True)

        output_layout.addWidget(self.xlsx_radio)
        output_layout.addWidget(self.txt_radio)
        left_layout.addWidget(output_group)

        scan_group = QGroupBox("Scan Options")
        scan_layout = QHBoxLayout(scan_group)

        self.cutoff_checkbox = QCheckBox("Cutoff")
        self.cutoff_edit = QLineEdit()
        self.cutoff_edit.setFixedWidth(45)
        self.cutoff_edit.setEnabled(False)

        scan_layout.addWidget(self.cutoff_checkbox)
        scan_layout.addWidget(self.cutoff_edit)
        left_layout.addWidget(scan_group)

        self.parallel_checkbox = QCheckBox("Multi-Core Processing")
        self.parallel_checkbox.setChecked(False)
        self.parallel_checkbox.setToolTip(
            "Process different RINEX files in parallel using up to "
            "(logical CPU count - 1) worker processes."
        )
        left_layout.addWidget(self.parallel_checkbox)

        self.start_button = QPushButton("START PROCESS")
        self.start_button.setMinimumHeight(42)
        left_layout.addWidget(self.start_button)

        lower_buttons = QHBoxLayout()

        self.stop_button = QPushButton("Terminate Process")
        self.stop_button.setMinimumHeight(42)
        self.stop_button.setEnabled(False)

        self.graph_button = QPushButton(
            "Generate SNR-Elev.\nGraphs of Selected File"
        )
        self.graph_button.setMinimumHeight(42)

        lower_buttons.addWidget(self.stop_button)
        lower_buttons.addWidget(self.graph_button)
        left_layout.addLayout(lower_buttons)
        left_layout.addStretch()

        self.file_table = FileTable(["File Name", "Start Epoch", "Status", "Progress"])
        self.file_table.setColumnWidth(1, 160)
        # Status takes the spare width; the trailing Progress column stays narrow.
        table_header = self.file_table.horizontalHeader()
        table_header.setStretchLastSection(False)
        table_header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.file_table.setColumnWidth(3, 80)

        root_layout.addWidget(left_panel)
        root_layout.addWidget(self.file_table, 1)

        self._initialize_carrier_to_noise_workflow()

    def SetAtxSelection(
        self,
        sourcePath: str | None,
        formattedPath: str | None,
        dateRanges: list,
    ) -> None:
        self.atx_source_path = sourcePath
        self.atx_formatted_path = formattedPath
        self.atx_date_ranges = list(dateRanges or [])

        displayPath = sourcePath or formattedPath or ""
        self.atx_file.setText(Path(displayPath).name if displayPath else "")
        self.atx_file.setToolTip(displayPath)

    def _update_cutoff_ui(self) -> None:
        self.cutoff_edit.setEnabled(
            self.cutoff_checkbox.isChecked() and not self._is_processing
        )
