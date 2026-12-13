from importlib.metadata import (
    PackageNotFoundError,
    version,
)
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from rinex_diagnosis.atxProcessor import atxProcessor
from rinex_diagnosis.FrequencyData import FrequencyData
from rinex_diagnosis.FrequencyUtils import FrequencyUtils
from rinex_diagnosis.gui.tabs.carrier_to_noise_tab import (
    CarrierToNoiseTab,
)
from rinex_diagnosis.gui.tabs.cycle_slip_tab import (
    CycleSlipTab,
)
from rinex_diagnosis.gui.tabs.epoch_availability_tab import (
    EpochAvailabilityTab,
)
from rinex_diagnosis.gui.tabs.gnss_visibility_tab import (
    GnssVisibilityTab,
)
from rinex_diagnosis.gui.tabs.multipath_tab import (
    MultipathTab,
)
from rinex_diagnosis.gui.tabs.rinex_filter_tab import (
    RinexFilterTab,
)
from rinex_diagnosis.gui.tabs.receiver_clock_jump_tab import (
    ReceiverClockJumpTab,
)
from rinex_diagnosis.gui.tabs.rinex_repair_tab import (
    RinexRepairTab,
)
from rinex_diagnosis.gui.tabs.roti_tab import (
    RotiTab,
)
from rinex_diagnosis.gui.tabs.rinex_download_tab import RinexDownloadTab
from rinex_diagnosis.gVar import gVar
from rinex_diagnosis.observation_import import crx2rnx_executable
from rinex_diagnosis.UserAssetBootstrapper import (
    UserAssetBootstrapper,
)


class MainWindow(QMainWindow):
    WINDOW_TITLE = "RINEX Diagnosis  v1.0"

    def __init__(self) -> None:
        super().__init__()

        self.atxProcessor = atxProcessor()

        self.blockSpecificFrequencies: dict[
            str,
            list[str],
        ] = {}

        self.PRNBased: dict[
            str,
            list[str],
        ] = {}

        self.allSpecificFrequenciesyConstellation: dict[
            str,
            set[str],
        ] = {}

        self.setWindowTitle(
            self.WINDOW_TITLE
        )

        self.resize(
            944,
            701,
        )

        self.setMinimumSize(
            960,
            738,
        )

        self.tabs = QTabWidget()

        self.epoch_availability_tab = (
            EpochAvailabilityTab()
        )

        self.gnss_visibility_tab = (
            GnssVisibilityTab()
        )

        self.carrier_to_noise_tab = (
            CarrierToNoiseTab()
        )

        self.cycle_slip_tab = (
            CycleSlipTab()
        )

        self.multipath_tab = (
            MultipathTab()
        )

        self.receiver_clock_jump_tab = (
            ReceiverClockJumpTab()
        )

        self.rinex_repair_tab = (
            RinexRepairTab()
        )

        self.rinex_filter_tab = (
            RinexFilterTab()
        )

        self.roti_tab = RotiTab()
        self.rinex_download_tab = RinexDownloadTab()

        self.tabs.addTab(self.rinex_download_tab, "RINEX Download")
        self.tabs.addTab(
            self.epoch_availability_tab,
            "Epoch Availability",
        )

        self.tabs.addTab(
            self.gnss_visibility_tab,
            "GNSS Visibility",
        )

        self.tabs.addTab(
            self.carrier_to_noise_tab,
            "Carrier to Noise Ratio",
        )

        self.tabs.addTab(
            self.cycle_slip_tab,
            "Cycle Slip",
        )

        self.tabs.addTab(
            self.multipath_tab,
            "Multipath",
        )

        self.tabs.addTab(
            self.receiver_clock_jump_tab,
            "Receiver Clock Jump",
        )

        self.tabs.addTab(
            self.rinex_repair_tab,
            "RINEX Repair",
        )

        self.tabs.addTab(
            self.rinex_filter_tab,
            "RINEX Filter",
        )

        self.tabs.addTab(
            self.roti_tab,
            "ROTI",
        )

        central = QWidget()
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)
        header = QWidget()
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(12, 6, 12, 6)
        header_layout.setSpacing(12)
        self.title_label = QLabel(self.WINDOW_TITLE)
        title_font = self.title_label.font()
        title_font.setPointSize(14)
        title_font.setBold(True)
        self.title_label.setFont(title_font)
        header_layout.addWidget(self.title_label)
        self.logo_label = self._create_logo_label(
            "NEU_logo.png", "Necmettin Erbakan University logo"
        )
        self.ktun_logo_label = self._create_logo_label(
            "KTUN_logo.png", "Konya Technical University logo"
        )
        # Title on the left, the logos pushed to the far right of the same row.
        header_layout.addStretch()
        header_layout.addWidget(self.logo_label)
        header_layout.addWidget(self.ktun_logo_label)
        main_layout.addWidget(header)
        main_layout.addWidget(self.tabs, 1)
        self.setCentralWidget(central)

        self.Form1_Load()

    @staticmethod
    def _create_logo_label(file_name: str, accessible_name: str) -> QLabel:
        """Header label with a logo; stays empty if the file is missing."""
        # Logo box in pixels (aspect ratio kept). The original size was 64 x 64.
        logo_size = 80
        label = QLabel()
        label.setAccessibleName(accessible_name)
        for folder in (
            UserAssetBootstrapper.GetDevelopmentInstallerAssetsFolder(),
            gVar.ProgramDefaultsFolder,
            gVar.UserProgramFolder,
        ):
            logo_path = Path(folder) / file_name
            if not logo_path.is_file():
                continue
            logo = QPixmap(str(logo_path))
            if not logo.isNull():
                label.setPixmap(logo.scaled(
                    logo_size, logo_size, Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                ))
                break
        return label

    @staticmethod
    def AppVersionInfo() -> str:
        try:
            return version(
                "rinex-diagnosis"
            )

        except PackageNotFoundError:
            return "1.0.0.0"

    def Form1_Load(self) -> None:
        try:
            (
                UserAssetBootstrapper
                .EnsureUserAssets()
            )

        except Exception as ex:
            QMessageBox.critical(
                self,
                "Startup Error",
                (
                    "Unable to prepare user "
                    "asset folders:\n"
                    f"{gVar.UserProgramFolder}"
                    "\n\n"
                    f"{ex}"
                ),
            )

            raise SystemExit(1) from ex

        self.LoadDefaultFrequencies()

        self.setWindowTitle(
            self.WINDOW_TITLE
        )

        necessaryFiles = (
            str(
                Path(
                    gVar.UserConfigFolder
                )
                / "default.config"
            ),
            str(crx2rnx_executable()),
            str(
                Path(
                    gVar.UserConfigFolder
                )
                / (
                    "BLOCK_TYPES_"
                    "SPECIFIC_FREQUENCIES.txt"
                )
            ),
        )

        for filePath in necessaryFiles:
            if not Path(
                filePath
            ).is_file():
                QMessageBox.critical(
                    self,
                    "File Missing",
                    (
                        "The necessary file "
                        "does not exist:\n"
                        f"{filePath}"
                        "\n\n"
                        "The application will "
                        "now exit."
                    ),
                )

                raise SystemExit(1)

        atxDirectory = Path(
            gVar.UserAtxFolder
        )
        atxDirectory.mkdir(
            parents=True,
            exist_ok=True,
        )

        defaultAtxSource: Path | None = None
        defaultFormattedPath: Path | None = None

        atxFiles = [
            path
            for path in atxDirectory.iterdir()
            if (
                path.is_file()
                and path.suffix.casefold()
                == ".atx"
            )
        ]

        if atxFiles:
            newestAtxFile = max(
                atxFiles,
                key=lambda path: (
                    path.stat().st_mtime
                ),
            )

            formattedCandidate = Path(
                self.atxProcessor
                .GetFormattedATXPath(
                    str(newestAtxFile)
                )
            )

            try:
                if (
                    not formattedCandidate.is_file()
                    or formattedCandidate.stat().st_mtime
                    < newestAtxFile.stat().st_mtime
                ):
                    self.PRNBased = (
                        self.atxProcessor
                        .GetPRNBasedBlockDict(
                            str(newestAtxFile)
                        )
                    )

                if formattedCandidate.is_file():
                    defaultAtxSource = newestAtxFile
                    defaultFormattedPath = (
                        formattedCandidate
                    )

            except Exception as ex:
                QMessageBox.warning(
                    self,
                    "ATX Warning",
                    (
                        "Unable to prepare the default "
                        "ANTEX file:\n"
                        f"{newestAtxFile}\n\n"
                        f"{ex}\n\n"
                        "You can select an ANTEX file "
                        "from Epoch Availability, "
                        "GNSS Visibility, Carrier "
                        "to Noise Ratio, Cycle Slip, or "
                        "RINEX Filter."
                    ),
                )

        if defaultFormattedPath is None:
            formattedFiles = [
                path
                for path in atxDirectory.iterdir()
                if (
                    path.is_file()
                    and path.suffix.casefold()
                    == ".batx"
                    and path.name.casefold()
                    .startswith("formatted_")
                )
            ]

            if formattedFiles:
                defaultFormattedPath = max(
                    formattedFiles,
                    key=lambda path: (
                        path.stat().st_mtime
                    ),
                )

        if (
            defaultFormattedPath is not None
            and defaultFormattedPath.is_file()
        ):
            gVar.dateRanges = (
                self.atxProcessor
                .ReadRangesFromFormattedATX(
                    str(defaultFormattedPath)
                )
            )
        else:
            gVar.dateRanges = []

        sourcePath = (
            str(defaultAtxSource)
            if defaultAtxSource is not None
            else None
        )
        formattedPath = (
            str(defaultFormattedPath)
            if defaultFormattedPath is not None
            else None
        )

        self.epoch_availability_tab.SetAtxSelection(
            sourcePath,
            formattedPath,
            gVar.dateRanges,
        )
        self.gnss_visibility_tab.SetAtxSelection(
            sourcePath,
            formattedPath,
            gVar.dateRanges,
        )
        self.carrier_to_noise_tab.SetAtxSelection(
            sourcePath,
            formattedPath,
            gVar.dateRanges,
        )
        self.cycle_slip_tab.SetAtxSelection(
            sourcePath,
            formattedPath,
            gVar.dateRanges,
        )
        self.multipath_tab.SetAtxSelection(
            sourcePath,
            formattedPath,
            gVar.dateRanges,
        )
        self.rinex_repair_tab.SetAtxSelection(
            sourcePath,
            formattedPath,
            gVar.dateRanges,
        )
        self.rinex_filter_tab.SetAtxSelection(
            sourcePath,
            formattedPath,
            gVar.dateRanges,
        )
        self.roti_tab.SetAtxSelection(
            sourcePath,
            formattedPath,
            gVar.dateRanges,
        )

        try:
            self.blockSpecificFrequencies = (
                self.atxProcessor
                .SpecificTypes()
            )

        except Exception:
            QMessageBox.warning(
                self,
                "Initialize Error",
                (
                    "Initialize Error, close "
                    "the application, check "
                    "the atx and specific "
                    "blocks files."
                ),
            )

            self.epoch_availability_tab.start_button.setEnabled(
                False
            )

        self.allSpecificFrequenciesyConstellation.clear()

        for (
            blockName,
            observationCodes,
        ) in (
            self.blockSpecificFrequencies.items()
        ):
            system = (
                blockName.split("-")[0]
            )

            if (
                system
                not in self
                .allSpecificFrequenciesyConstellation
            ):
                self.allSpecificFrequenciesyConstellation[
                    system
                ] = set()

            for code in observationCodes:
                self.allSpecificFrequenciesyConstellation[
                    system
                ].add(code)

        self.epoch_availability_tab.blockSpecificFrequencies = (
            self.blockSpecificFrequencies
        )

        self.epoch_availability_tab.allSpecificFrequenciesyConstellation = (
            self.allSpecificFrequenciesyConstellation
        )

    def LoadDefaultFrequencies(
        self,
    ) -> None:
        defaultFrequencyConfigFile = (
            Path(
                gVar.UserConfigFolder
            )
            / "default.config"
        )

        Path(
            gVar.UserConfigFolder
        ).mkdir(
            parents=True,
            exist_ok=True,
        )

        if defaultFrequencyConfigFile.is_file():
            freqMap = (
                FrequencyUtils
                .LoadFrequenciesFromFile(
                    str(
                        defaultFrequencyConfigFile
                    )
                )
            )

            FrequencyData.SetFrequencies(
                freqMap
            )

        else:
            defaultConfigLines = [
                (
                    "#Write the frequencies "
                    "divided by space"
                ),
                (
                    "#If it's empty after "
                    "semicolon, program will "
                    "not check the frequencies"
                ),
                (
                    "#This file will be created "
                    "automatically if deleted"
                ),
                "G:C1C C2W",
                "R:C1C C2C",
                "E:C1C C5Q",
                "C2:C2I L2I",
                "C3:C2I L2I",
                "J:C1C C2L",
                "I:C1C C5A",
            ]

            defaultFrequencyConfigFile.write_text(
                "\n".join(
                    defaultConfigLines
                )
                + "\n",
                encoding="utf-8",
            )

            QMessageBox.information(
                self,
                self.WINDOW_TITLE,
                (
                    "Default frequency config "
                    "file created."
                ),
            )
