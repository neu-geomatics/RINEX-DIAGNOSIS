"""ROTI input controls for Loose TurboEdit, ROTI processing, and plots."""

from pathlib import Path

from PySide6.QtCore import QLocale
from PySide6.QtGui import QDoubleValidator
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from rinex_diagnosis.gui.tabs.roti_workflow import RotiWorkflowMixin
from rinex_diagnosis.gui.widgets.file_table import FileTable
from rinex_diagnosis.gui.widgets.gnss_selector import GnssSelector
from rinex_diagnosis.gVar import gVar


class RotiTab(RotiWorkflowMixin, QWidget):
    """Ninth module, following the Multipath controls and table layout."""

    def __init__(self, parent: QWidget | None = None) -> None:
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

        frequency_group = QGroupBox("Frequency Config")
        frequency_layout = QVBoxLayout(frequency_group)
        self.frequency_config_button = QPushButton("Frequency Config File")
        default_config = Path(gVar.UserConfigFolder) / "default.config"
        self.lastSelectedConfigFile = str(default_config)
        self.frequency_file_label = QLabel(
            default_config.name if default_config.is_file() else "Frequency File"
        )
        frequency_layout.addWidget(self.frequency_config_button)
        frequency_layout.addWidget(self.frequency_file_label)
        left_layout.addWidget(frequency_group)

        cutoff_row = QHBoxLayout()
        self.cutoff_label = QLabel("Cut-Off")
        self.cutoff_edit = QLineEdit()
        self.cutoff_edit.setFixedWidth(50)
        self.cutoff_edit.setPlaceholderText("opt.")
        self.cutoff_edit.setToolTip(
            "Leave blank for no elevation cut-off; "
            "enter a non-negative integer to apply one."
        )
        cutoff_row.addWidget(self.cutoff_label)
        cutoff_row.addWidget(self.cutoff_edit)
        cutoff_row.addStretch()
        left_layout.addLayout(cutoff_row)

        moving_window_row = QHBoxLayout()
        self.moving_window_label = QLabel("Moving window (min)")
        self.moving_window_edit = QLineEdit()
        self.moving_window_edit.setFixedWidth(50)
        self.moving_window_edit.setToolTip(
            "Enter the moving window in minutes as a non-negative number "
            "(for example, 5 or 2.5)."
        )
        moving_window_validator = QDoubleValidator(self.moving_window_edit)
        moving_window_validator.setBottom(0.0)
        moving_window_validator.setNotation(QDoubleValidator.Notation.StandardNotation)
        numeric_locale = QLocale.c()
        numeric_locale.setNumberOptions(QLocale.NumberOption.RejectGroupSeparator)
        moving_window_validator.setLocale(numeric_locale)
        self.moving_window_edit.setValidator(moving_window_validator)
        moving_window_row.addWidget(self.moving_window_label)
        moving_window_row.addWidget(self.moving_window_edit)
        moving_window_row.addStretch()
        left_layout.addLayout(moving_window_row)

        self.parallel_checkbox = QCheckBox("Multi-Core Processing")
        self.parallel_checkbox.setChecked(False)
        self.parallel_checkbox.setToolTip(
            "Process independent RINEX files in separate CPU processes "
            "(reserving one logical CPU when possible)."
        )
        left_layout.addWidget(self.parallel_checkbox)

        self.start_button = QPushButton("Process using\ncode and phase data")
        self.start_button.setMinimumHeight(44)
        left_layout.addWidget(self.start_button)

        self.doppler_start_button = QPushButton("Process using\ndoppler data")
        self.doppler_start_button.setMinimumHeight(44)
        left_layout.addWidget(self.doppler_start_button)

        self.roti_plot_button = QPushButton(
            "Generate ROTI plots\nof the selected RINEX"
        )
        self.roti_plot_button.setMinimumHeight(54)
        left_layout.addWidget(self.roti_plot_button)

        self.terminate_button = QPushButton("Terminate Process")
        self.terminate_button.setMinimumHeight(44)
        self.terminate_button.setEnabled(False)
        left_layout.addWidget(self.terminate_button)
        left_layout.addStretch()

        self.file_table = FileTable(["File Name", "Start Epoch", "Status", "Progress"])
        self.file_table.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
        )
        table_header = self.file_table.horizontalHeader()
        table_header.setStretchLastSection(False)
        table_header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.file_table.setColumnWidth(3, 80)
        root_layout.addWidget(left_panel)
        root_layout.addWidget(self.file_table, 1)

        self._initialize_roti_workflow()

    def SetAtxSelection(
        self, sourcePath: str | None, formattedPath: str | None, dateRanges: list
    ) -> None:
        self.atx_source_path = sourcePath
        self.atx_formatted_path = formattedPath
        self.atx_date_ranges = list(dateRanges or [])
        displayPath = sourcePath or formattedPath or ""
        self.atx_file.setText(Path(displayPath).name if displayPath else "")
        self.atx_file.setToolTip(displayPath)
        self.roti_navigation_by_file.clear()
