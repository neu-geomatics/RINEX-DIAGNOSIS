from pathlib import Path

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from rinex_diagnosis.FrequencyData import FrequencyData
from rinex_diagnosis.FrequencyUtils import FrequencyUtils
from rinex_diagnosis.gVar import gVar


class InputDialogForm(QDialog):
    SYSTEM_ROWS = (
        ("G", "GPS"),
        ("R", "GLONASS"),
        ("E", "GALILEO"),
        ("C2", "BEIDOU-2"),
        ("C3", "BEIDOU-3"),
        ("J", "QZSS"),
        ("I", "IRNSS"),
    )

    def __init__(self, parent=None) -> None:
        super().__init__(parent)

        self.f_configFiles: list[str] = []
        self.SelectedFilePathToLoad: str | None = None
        self._loaded = False

        self.setWindowTitle("Frequency Config")
        self.setModal(True)

        root = QVBoxLayout(self)

        fileRow = QHBoxLayout()
        fileRow.addWidget(QLabel("Config File"))

        self.comboBox1 = QComboBox()
        # Room for about 30 characters; a longer config name widens the box.
        self.comboBox1.setMinimumContentsLength(30)
        self.comboBox1.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContents
        )
        fileRow.addWidget(self.comboBox1, 1)

        self.button1 = QPushButton("New Config")
        fileRow.addWidget(self.button1)

        root.addLayout(fileRow)

        grid = QGridLayout()
        self._editors: dict[str, QLineEdit] = {}

        for row, (system, label) in enumerate(self.SYSTEM_ROWS):
            grid.addWidget(QLabel(label), row, 0)
            editor = QLineEdit()
            self._editors[system] = editor
            grid.addWidget(editor, row, 1)

        root.addLayout(grid)

        self.buttonBox = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        root.addWidget(self.buttonBox)

        self.comboBox1.currentIndexChanged.connect(
            self.comboBox1_SelectedIndexChanged
        )
        self.button1.clicked.connect(self.button1_Click)
        self.buttonBox.accepted.connect(self.btnAccept_Click)
        self.buttonBox.rejected.connect(self.btnCancel_Click)

    @property
    def SelectedConfigFilePath(self) -> str | None:
        idx = self.comboBox1.currentIndex()

        if 0 <= idx < len(self.f_configFiles):
            return self.f_configFiles[idx]

        return None

    def GetFrequencies(self) -> dict[str, list[str]]:
        return {
            system: [
                item
                for item in editor.text().split()
                if item
            ]
            for system, editor in self._editors.items()
        }

    def showEvent(self, event) -> None:
        super().showEvent(event)

        if not self._loaded:
            self._loaded = True
            self.InputDialogForm_Load()
            # The names are loaded after the first layout pass; resize once so
            # the longest config file name fits in the box.
            self.adjustSize()

    def btnAccept_Click(self) -> None:
        self.accept()

    def btnCancel_Click(self) -> None:
        self.reject()

    def InputDialogForm_Load(self) -> None:
        configFolder = Path(gVar.UserConfigFolder)
        configFolder.mkdir(parents=True, exist_ok=True)

        initTxt = list(configFolder.glob("*.config"))
        defaultFilePath = configFolder / "default.config"

        self.f_configFiles.clear()
        self.comboBox1.clear()

        if defaultFilePath.is_file():
            self.f_configFiles.append(str(defaultFilePath))
            self.comboBox1.addItem(defaultFilePath.name)

        for init in initTxt:
            if init.resolve() != defaultFilePath.resolve():
                self.f_configFiles.append(str(init))
                self.comboBox1.addItem(init.name)

        if self.f_configFiles:
            selectedIndex = 0

            if self.SelectedFilePathToLoad:
                wanted = self.SelectedFilePathToLoad.casefold()

                for index, path in enumerate(self.f_configFiles):
                    if path.casefold() == wanted:
                        selectedIndex = index
                        break

            self.comboBox1.setCurrentIndex(selectedIndex)
            self.LoadFrequenciesFromFile(
                self.f_configFiles[selectedIndex]
            )
            self._update_editability_for_path(
                self.f_configFiles[selectedIndex]
            )

        else:
            self.comboBox1.setEditText(
                "No frequency config file found"
            )

    def LoadFrequenciesFromFile(
        self,
        filePath: str,
    ) -> None:
        for editor in self._editors.values():
            editor.clear()

        freqMap = FrequencyUtils.LoadFrequenciesFromFile(filePath)

        for system, frequencies in freqMap.items():
            if system in self._editors:
                self._editors[system].setText(
                    " ".join(frequencies)
                )

        FrequencyData.SetFrequencies(freqMap)

    def comboBox1_SelectedIndexChanged(
        self,
        selectedIndex: int,
    ) -> None:
        if not (0 <= selectedIndex < len(self.f_configFiles)):
            return

        selectedFile = self.f_configFiles[selectedIndex]
        self.LoadFrequenciesFromFile(selectedFile)
        self._update_editability_for_path(selectedFile)

    def _update_editability_for_path(
        self,
        selectedFile: str,
    ) -> None:
        isDefault = (
            Path(selectedFile).name.casefold()
            == "default.config"
        )

        self.SetTextBoxEditability(
            not isDefault
        )

    def SetTextBoxEditability(
        self,
        editable: bool,
    ) -> None:
        for editor in self._editors.values():
            editor.setReadOnly(not editable)

    def button1_Click(self) -> None:
        configFolder = Path(gVar.UserConfigFolder)
        configFolder.mkdir(parents=True, exist_ok=True)

        existingConfigs = list(
            configFolder.glob("new-*.config")
        )

        maxIndex = 0

        for file in existingConfigs:
            fileName = file.stem

            if fileName.startswith("new-"):
                try:
                    index = int(fileName[4:])
                except ValueError:
                    continue

                if index > maxIndex:
                    maxIndex = index

        newConfigFileName = f"new-{maxIndex + 1}.config"
        newConfigPath = configFolder / newConfigFileName

        defaultContent = [
            "#Separate observation codes by spaces and alternative groups by or",
            "#If it's empty after semicolon, program will not check the frequencies",
            "G:",
            "R:",
            "E:",
            "C2:",
            "C3:",
            "J:",
            "I:",
        ]

        newConfigPath.write_text(
            "\n".join(defaultContent) + "\n",
            encoding="utf-8",
        )

        self.f_configFiles.append(str(newConfigPath))
        self.comboBox1.addItem(newConfigFileName)
        self.comboBox1.setCurrentIndex(
            self.comboBox1.count() - 1
        )

        self.LoadFrequenciesFromFile(str(newConfigPath))

        QMessageBox.information(
            self,
            "Rinex Diagnosis",
            "New config file created: " + newConfigFileName,
        )
