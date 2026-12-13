import asyncio
import gzip
import math
import multiprocessing
import os
import re
import threading
from concurrent.futures import Future, ThreadPoolExecutor, ProcessPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QMessageBox,
    QProgressDialog,
    QTableWidgetItem,
)

from rinex_diagnosis.atxProcessor import atxProcessor
from rinex_diagnosis.BasicCutoffHandler import BasicCutoffHandler
from rinex_diagnosis.BasicHandler import (
    BasicHandler,
    ProcessingCanceled,
    get_special_event_record_count,
)
from rinex_diagnosis.curlDownloader import (
    CurlDownloader,
    CurlDownloadResult,
)
from rinex_diagnosis.FrequencyCutoffHandler import FrequencyCutoffHandler
from rinex_diagnosis.FrequencyData import FrequencyData
from rinex_diagnosis.FrequencyUtils import FrequencyUtils
from rinex_diagnosis.FrequencyHandler import FrequencyHandler
from rinex_diagnosis.plot_time_axis import X_AXIS_LABEL, rinex_time_axis
from rinex_diagnosis.process_cancel import ProcessStopFlag
from rinex_diagnosis.gui.observation_import import (
    OBSERVATION_FILE_FILTER,
    ensure_imported_observations,
    prepare_imported_observations,
    release_imported_observations,
)
from rinex_diagnosis.gVar import gVar
from rinex_diagnosis.InputDialogForm import InputDialogForm
from rinex_diagnosis.OrbFileMapper import OrbFileMapper
from rinex_diagnosis.ParseEpochLine import RinexUtils
from rinex_diagnosis.RinexNavParser import RinexNavParser
from rinex_diagnosis.calculateCutOff import calculateCutOff
from rinex_diagnosis.readHeader import readHeader
from rinex_diagnosis.zUtil import zUtil


_visibility_process_cancel = None
_visibility_process_progress = None


def _initialize_visibility_process(cancel, progress_array=None):
    global _visibility_process_cancel, _visibility_process_progress
    _visibility_process_cancel = cancel
    # One shared integer slot per imported file for its scan percentage.
    _visibility_process_progress = progress_array


def _shutdown_visibility_pool(pool, finished, canceled=False, futures=()):
    """Stop the pool off the GUI thread; confirm worker exit before GUI reset."""
    try:
        if canceled:
            # Let workers respond to the shared cancellation event first.
            _, unfinished = wait(futures, timeout=2.0)
            if unfinished:
                # Python 3.13 ProcessPoolExecutor has no public terminate_workers().
                # Stop any remaining workers after the cooperative grace period.
                processes = list((getattr(pool, "_processes", None) or {}).values())
                for process in processes:
                    if process.is_alive():
                        process.terminate()
                for process in processes:
                    process.join(timeout=1.0)
                for process in processes:
                    if process.is_alive():
                        process.kill()

        pool.shutdown(wait=True, cancel_futures=True)
    except BaseException as error:
        finished.set_exception(error)
    else:
        finished.set_result(None)


def _visibility_scan_process(
    file_path, mode, cutoff, systems, date_ranges, frequency_map, antex_prns=None,
    progress_index=None,
):
    """Standalone, picklable per-RINEX CPU worker (safe with spawn on Windows)."""
    FrequencyData.SetFrequencies(frequency_map)
    cancel = _visibility_process_cancel
    if cancel is None:
        raise RuntimeError("GNSS Visibility worker was not initialized with the shared cancellation event.")
    if cancel.is_set():
        raise ProcessingCanceled()
    array = _visibility_process_progress
    progress = None
    if array is not None and progress_index is not None:
        def progress(percent):
            array[progress_index] = percent
    if mode == "PRN-Only":
        job = BasicHandler.Run(
            file_path, systems, cancel, dateRanges=date_ranges, antex_prns=antex_prns,
            progress=progress,
        )
    elif mode == "PRN+Cutoff":
        job = BasicCutoffHandler.Run(
            file_path, cutoff, systems, False, cancel,
            dateRanges=date_ranges, antex_prns=antex_prns, progress=progress,
        )
    elif mode == "Frequency-Only":
        job = FrequencyHandler.Run(
            file_path, systems, cancel, dateRanges=date_ranges, antex_prns=antex_prns,
            progress=progress,
        )
    else:
        job = FrequencyCutoffHandler.Run(
            file_path, cutoff, systems, False, cancel,
            dateRanges=date_ranges, antex_prns=antex_prns, progress=progress,
        )
    return asyncio.run(job)


def _visibility_pdf_process(
    rinex_file, mode, output_file, date_ranges, frequency_map, antex_prns=None,
):
    """Compute PDOP and render one RINEX PDF in a separate process."""
    # Spawned workers do not inherit FrequencyData from the GUI process.
    FrequencyData.SetFrequencies(frequency_map)
    rinex = Path(rinex_file)
    output = Path(output_file)
    temporary = output.with_suffix('.pdf.tmp')
    workflow = GnssVisibilityWorkflowMixin
    try:
        epoch_file = workflow._visibility_epoch_output_path(rinex, mode)
        epoch_keys = []
        epochs, systems, counts = workflow._read_visibility_plot_data(epoch_file, epoch_keys=epoch_keys)
        cutoff = workflow._read_visibility_cutoff(epoch_file) if mode in ('PRN+Cutoff', 'Frequency+Cutoff') else None
        pdop = workflow._compute_visibility_pdop_series(
            rinex, mode, epoch_keys, systems, cutoff, date_ranges, antex_prns,
        )
        workflow._write_visibility_pdf(temporary, rinex.name, mode, epochs, systems, counts, pdop)
        temporary.replace(output)
        return str(output)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


@dataclass
class NavigationPreparationResult:
    FailedDownloads: list[CurlDownloadResult]


class GnssVisibilityWorkflowMixin:
    def _initialize_gnss_visibility_workflow(
        self,
    ) -> None:
        self._cancel_event = threading.Event()
        self._is_processing = False

        self.userSelectedSys2: list[str] = []

        defaultConfigFile = (
            Path(gVar.UserConfigFolder)
            / "default.config"
        )

        self.lastSelectedConfigFile: str | None = (
            str(defaultConfigFile)
            if defaultConfigFile.is_file()
            else None
        )

        if self.lastSelectedConfigFile is not None:
            self.frequency_file_label.setText(
                defaultConfigFile.name
            )

        self._visibility_executor: (
            ThreadPoolExecutor | ProcessPoolExecutor | None
        ) = None

        self._visibility_multicore_futures = []
        self._visibility_multicore_enabled = False
        self._visibility_process_cancel_event = None
        self._visibility_shutdown_future = None
        self._visibility_finish_request = None

        self._visibility_future: (
            Future | None
        ) = None

        self._visibility_current_index = 0
        self._visibility_current_file = ""
        self._visibility_mode = ""
        self._visibility_cutoff_input = 0
        self._visibility_antex_prns: frozenset[str] | None = None
        self._visibility_phase = "idle"

        self._visibility_state_lock = (
            threading.Lock()
        )
        self._background_progress_value = 0
        self._background_current_process = ""
        # Per-file Progress column: single-core worker reports (row -> percent),
        # the multi-core shared array, and what each row currently shows.
        self._visibility_percent_updates: dict[int, int] = {}
        self._visibility_progress_array = None
        self._visibility_shown_percent: dict[int, int] = {}

        self._visibility_timer = QTimer(self)
        self._visibility_timer.setInterval(50)
        self._visibility_timer.timeout.connect(
            self._poll_visibility_processing
        )

        self.import_button.clicked.connect(
            self.ImportRinexFiles
        )
        self.clear_button.clicked.connect(
            self.button5_Click
        )
        self.start_button.clicked.connect(
            self.button4_Click
        )
        self.terminate_button.clicked.connect(
            self.terminateProcess_Click
        )
        self.frequency_config_button.clicked.connect(
            self.button6_Click
        )
        self.visibility_plot_button.clicked.connect(
            self.generateVisibilityPlots_Click
        )
        self.atx_button.clicked.connect(
            self.selectAtxFile_Click
        )

    def _load_visibility_antex_prns(self) -> frozenset[str] | None:
        """Read PRN membership once per batch, independently of validity dates.

        Use the source ANTEX because the formatted range cache does not include
        every constellation (for example, NavIC). Each scan then uses O(1) lookups.
        """
        source_path = self.atx_source_path
        if not source_path:
            return (
                frozenset(item.SatellitePRN.strip().upper() for item in self.atx_date_ranges)
                if self.atx_date_ranges else None
            )

        satellite_id = re.compile(rb"[GREJCIS][0-9]{2}\Z")
        prns: set[str] = set()
        with Path(source_path).open("rb") as source:
            for line in source:
                if line[60:80].strip() != b"TYPE / SERIAL NO":
                    continue
                prn = line[20:40].strip().upper()
                if satellite_id.fullmatch(prn) and prn[1:3] != b"00":
                    prns.add(prn.decode("ascii"))
        if not prns:
            raise ValueError("No satellite PRNs were found in the selected ANTEX file.")
        return frozenset(prns)

    def _get_selected_visibility_mode(self) -> str:
        if self.prn_only_radio.isChecked():
            return "PRN-Only"

        if self.prn_cutoff_radio.isChecked():
            return "PRN+Cutoff"

        if self.frequency_radio.isChecked():
            return "Frequency-Only"

        if self.frequency_cutoff_radio.isChecked():
            return "Frequency+Cutoff"

        return ""

    @staticmethod
    def _visibility_epoch_output_path(rinexFile: Path, mode: str) -> Path:
        outputDir = rinexFile.parent / mode
        epochFile = outputDir / ("Epoch_Wise_Output_" + rinexFile.name + ".txt")
        legacyFile = outputDir / ("Output_" + rinexFile.name + ".txt")
        if not epochFile.is_file() and legacyFile.is_file():
            return legacyFile
        return epochFile

    @staticmethod
    def _write_visibility_outputs(rinexFile: Path, mode: str, results: list[str]) -> None:
        outputDir = rinexFile.parent / mode
        outputDir.mkdir(parents=True, exist_ok=True)
        epochFile = outputDir / ("Epoch_Wise_Output_" + rinexFile.name + ".txt")
        epochFile.write_text("\n".join(results) + "\n", encoding="utf-8")
        _, systems, counts = GnssVisibilityWorkflowMixin._read_visibility_plot_data(
            epochFile, allow_empty=True,
        )
        # Include zero-count epochs, using the same system order as the scan output.
        rows = [("", systems)]
        rows.append(("Mean_Sat_Num:", [
            f"{sum(counts[system]) / len(counts[system]):.1f}" if counts[system] else "N/A"
            for system in systems
        ]))
        rows.append(("Max_Sat_Num:", [
            str(max(counts[system])) if counts[system] else "N/A" for system in systems
        ]))
        rows.append(("Min_Sat_Num:", [
            str(min(counts[system])) if counts[system] else "N/A" for system in systems
        ]))
        widths = [max(8, *(len(values[i]) for _, values in rows)) for i in range(len(systems))]
        summary = "\n".join(
            label.ljust(16) + " ".join(value.rjust(width) for value, width in zip(values, widths))
            for label, values in rows
        ) + "\n"
        summaryFile = outputDir / ("Summary_Output_" + rinexFile.name + ".txt")
        summaryFile.write_text(summary, encoding="utf-8")

    @staticmethod
    def _read_visibility_plot_data(
        outputFile: Path,
        *,
        allow_empty: bool = False,
        epoch_keys: list[str] | None = None,
    ) -> tuple[
        list[datetime],
        list[str],
        dict[str, list[int]],
    ]:
        lines = outputFile.read_text(
            encoding="utf-8-sig"
        ).splitlines()

        headerIndex = -1
        systems: list[str] = []

        for index, line in enumerate(lines):
            fields = line.split()

            if fields and fields[0] == "Epoch":
                systems = fields[1:]
                headerIndex = index
                break

        if headerIndex < 0 or not systems:
            raise ValueError(
                "Satellite-count header was not found in the output file."
            )

        epochs: list[datetime] = []
        counts = {
            system: []
            for system in systems
        }

        expectedFields = 2 + len(systems)

        for line in lines[headerIndex + 1:]:
            fields = line.split()

            if len(fields) < expectedFields:
                continue

            try:
                epoch_key = fields[0] + " " + fields[1]
                epoch = datetime.fromisoformat(epoch_key)

                values = [
                    int(float(value))
                    for value in fields[
                        2:2 + len(systems)
                    ]
                ]

            except ValueError:
                continue

            epochs.append(epoch)
            if epoch_keys is not None:
                epoch_keys.append(epoch_key.rstrip("0").rstrip(".") if "." in fields[1] else epoch_key)

            for system, value in zip(
                systems,
                values,
            ):
                counts[system].append(value)

        if not epochs and not allow_empty:
            raise ValueError(
                "No epoch-wise satellite counts were found in the output file."
            )

        return epochs, systems, counts

    @staticmethod
    def _read_visibility_cutoff(
        outputFile: Path,
    ) -> float | None:
        for line in outputFile.read_text(
            encoding="utf-8-sig"
        ).splitlines():
            match = re.search(
                r"CUTOFF\s*:\s*([-+]?\d+(?:\.\d+)?)",
                line,
                flags=re.IGNORECASE,
            )

            if match is not None:
                return float(match.group(1))

        return None

    @staticmethod
    def _find_visibility_ephemeris(
        candidates,
        epoch: datetime,
    ):
        closest = None
        closestSeconds = None

        for candidate in candidates:
            differenceSeconds = abs(
                (
                    candidate.Epoch - epoch
                ).total_seconds()
            )

            if (
                closestSeconds is None
                or differenceSeconds < closestSeconds
            ):
                closest = candidate
                closestSeconds = differenceSeconds

        return closest

    @staticmethod
    def _compute_geometry_pdop(
        receiverPosition: tuple[float, float, float],
        satellitePositions: list[
            tuple[float, float, float]
        ],
    ) -> float:
        # Four unknowns are represented in the geometry-only model:
        # receiver X/Y/Z and one receiver-clock term.  Therefore fewer
        # than four usable satellites cannot produce PDOP.
        if len(satellitePositions) < 4:
            return 0.0

        import numpy as np

        receiver = np.asarray(
            receiverPosition,
            dtype=float,
        )
        designRows: list[list[float]] = []

        for satellitePosition in satellitePositions:
            satellite = np.asarray(
                satellitePosition,
                dtype=float,
            )
            difference = satellite - receiver
            geometricRange = float(
                np.linalg.norm(difference)
            )

            if (
                not math.isfinite(geometricRange)
                or geometricRange <= 0.0
            ):
                continue

            unitLineOfSight = (
                difference / geometricRange
            )

            designRows.append(
                [
                    float(unitLineOfSight[0]),
                    float(unitLineOfSight[1]),
                    float(unitLineOfSight[2]),
                    1.0,
                ]
            )

        if len(designRows) < 4:
            return 0.0

        designMatrix = np.asarray(
            designRows,
            dtype=float,
        )
        normalMatrix = (
            designMatrix.T @ designMatrix
        )

        # Geometry-only and unweighted PDOP, matching MATLAB:
        # Qx = pinv(A' * A)
        # PDOP = sqrt(Qx(1,1) + Qx(2,2) + Qx(3,3))
        cofactorMatrix = np.linalg.pinv(
            normalMatrix
        )
        pdopSquared = float(
            cofactorMatrix[0, 0]
            + cofactorMatrix[1, 1]
            + cofactorMatrix[2, 2]
        )

        if (
            not math.isfinite(pdopSquared)
            or pdopSquared < 0.0
        ):
            return 0.0

        pdop = math.sqrt(pdopSquared)

        if not math.isfinite(pdop):
            return 0.0

        return pdop

    @staticmethod
    def _classify_visibility_satellite(
        prn: str,
        epoch: datetime,
        dateRanges,
    ) -> tuple[str | None, str | None]:
        satelliteType = prn[0:1]
        beidouBlock = None

        if satelliteType == "S":
            return None, None

        if satelliteType == "C":
            beidouBlock = (
                atxProcessor.GetCorrespondingBlock(
                    dateRanges,
                    epoch,
                    prn,
                )
            )

            if beidouBlock is None:
                return None, None

            if "BEIDOU-2" in beidouBlock:
                satelliteType = "C2"

            elif "BEIDOU-3" in beidouBlock:
                satelliteType = "C3"

            else:
                return None, None

        return satelliteType, beidouBlock

    @staticmethod
    def _satellite_xyz_for_pdop(
        prn: str,
        epoch: datetime,
        beidouBlock: str | None,
        ephemeridesByPRN: dict[str, list],
        glonassEphemeridesByPRN: dict[
            str,
            list,
        ],
    ) -> tuple[float, float, float] | None:
        if prn.startswith("R"):
            ephemeris = (
                GnssVisibilityWorkflowMixin
                ._find_visibility_ephemeris(
                    glonassEphemeridesByPRN.get(
                        prn,
                        (),
                    ),
                    epoch,
                )
            )

            if ephemeris is None:
                return None

            satelliteX, satelliteY, satelliteZ = (
                RinexNavParser.ComputeRECEF(
                    ephemeris,
                    epoch,
                )
            )

        else:
            ephemeris = (
                GnssVisibilityWorkflowMixin
                ._find_visibility_ephemeris(
                    ephemeridesByPRN.get(
                        prn,
                        (),
                    ),
                    epoch,
                )
            )

            if ephemeris is None:
                return None

            if prn.startswith("C"):
                if (
                    RinexNavParser
                    .GetBeiDouOrbitTypeFromBlock(
                        beidouBlock
                    )
                    is None
                ):
                    return None

                satelliteX, satelliteY, satelliteZ = (
                    RinexNavParser.ComputeECEF(
                        ephemeris,
                        epoch,
                        beidouBlock,
                    )
                )

            else:
                satelliteX, satelliteY, satelliteZ = (
                    RinexNavParser.ComputeECEF(
                        ephemeris,
                        epoch,
                    )
                )

        # RinexNavParser returns broadcast-orbit ECEF in kilometres,
        # while APPROX POSITION XYZ is stored in metres.
        return (
            satelliteX * 1000.0,
            satelliteY * 1000.0,
            satelliteZ * 1000.0,
        )

    @staticmethod
    def _load_visibility_navigation(
        mapper: OrbFileMapper,
        epoch: datetime,
        navigationCache: dict[
            str,
            tuple[
                dict[str, list],
                dict[str, list],
            ],
        ],
    ) -> tuple[
        dict[str, list],
        dict[str, list],
    ]:
        navDataFilePath = mapper.GetFileForDate(
            epoch
        )

        if (
            not navDataFilePath
            or not Path(navDataFilePath).is_file()
        ):
            raise FileNotFoundError(
                "Navigation data file not found for "
                + epoch.strftime("%Y-%m-%d")
                + "."
            )

        cacheKey = str(
            Path(navDataFilePath).resolve()
        )

        cached = navigationCache.get(cacheKey)

        if cached is not None:
            return cached

        ephemerides = RinexNavParser.LoadEphemerides(
            navDataFilePath
        )
        glonassEphemerides = (
            RinexNavParser.LoadGlonassEphemerides(
                navDataFilePath
            )
        )

        ephemeridesByPRN: dict[
            str,
            list,
        ] = {}
        glonassEphemeridesByPRN: dict[
            str,
            list,
        ] = {}

        for ephemeris in ephemerides:
            ephemeridesByPRN.setdefault(
                ephemeris.PRN,
                [],
            ).append(ephemeris)

        for ephemeris in glonassEphemerides:
            glonassEphemeridesByPRN.setdefault(
                ephemeris.PRN,
                [],
            ).append(ephemeris)

        loaded = (
            ephemeridesByPRN,
            glonassEphemeridesByPRN,
        )
        navigationCache[cacheKey] = loaded
        return loaded

    @staticmethod
    def _compute_visibility_pdop_series(
        rinexFile: Path,
        mode: str,
        outputEpochs: list[str] | list[datetime],
        systems: list[str],
        cutoff: float | None,
        dateRanges,
        antex_prns: frozenset[str] | None = None,
    ) -> dict[str, list[float]]:
        rinexFileContent = rinexFile.read_text(
            encoding="utf-8-sig"
        ).splitlines()

        endHeaderIndex = -1
        receiverPosition = (
            0.0,
            0.0,
            0.0,
        )
        observationHeaderLines: list[str] = []

        for index, line in enumerate(
            rinexFileContent
        ):
            if "SYS / # / OBS TYPES" in line:
                observationHeaderLines.append(line)

            if "APPROX POSITION XYZ" in line:
                parts = line.strip().split()

                if len(parts) >= 3:
                    receiverPosition = (
                        float(parts[0]),
                        float(parts[1]),
                        float(parts[2]),
                    )

            if "END OF HEADER" in line:
                endHeaderIndex = index + 1
                break

        if endHeaderIndex < 0:
            raise ValueError(
                "END OF HEADER was not found in the RINEX file."
            )

        receiverNorm = math.sqrt(
            receiverPosition[0] ** 2
            + receiverPosition[1] ** 2
            + receiverPosition[2] ** 2
        )

        if receiverNorm < 1000.0:
            raise ValueError(
                "Usable APPROX POSITION XYZ receiver coordinates were not found in the RINEX header."
            )

        frequencyMode = mode in (
            "Frequency-Only",
            "Frequency+Cutoff",
        )
        cutoffMode = mode in (
            "PRN+Cutoff",
            "Frequency+Cutoff",
        )

        if cutoffMode and cutoff is None:
            raise ValueError(
                "The processed elevation cut-off value could not be read from the GNSS Visibility output."
            )

        headerObservationTypes: dict[
            str,
            list[str],
        ] = {}
        userObservationTypes: dict[
            str,
            list[str],
        ] = {}

        if frequencyMode:
            headerObservationTypes = (
                readHeader.getObservationTypes(
                    observationHeaderLines
                )
            )
            headerObservationTypes.pop(
                "S",
                None,
            )
            userObservationTypes = FrequencyUtils.ResolveForHeader(
                FrequencyData.GetAllFrequencies(), headerObservationTypes, systems,
            )

        # Keep the original RINEX precision for matching, including the seventh
        # fractional digit that datetime cannot represent in geometry/plots.
        normalizedOutputEpochs = [
            epoch if isinstance(epoch, str) else (
                epoch.isoformat(" ").rstrip("0") if epoch.microsecond else epoch.isoformat(" ")
            ) for epoch in outputEpochs
        ]
        outputEpochSet = set(
            normalizedOutputEpochs
        )
        satellitePositionsByEpoch: dict[
            str,
            dict[
                str,
                list[
                    tuple[float, float, float]
                ],
            ],
        ] = {
            epoch: {
                system: []
                for system in systems
            }
            for epoch in normalizedOutputEpochs
        }

        mapper = OrbFileMapper(
            str(rinexFile.parent / "navdata")
        )
        navigationCache: dict[
            str,
            tuple[
                dict[str, list],
                dict[str, list],
            ],
        ] = {}

        index = endHeaderIndex

        while index < len(rinexFileContent):
            currentLine = rinexFileContent[index]

            if not currentLine.startswith(">"):
                index += 1
                continue

            specialRecordCount = (
                get_special_event_record_count(
                    currentLine
                )
            )

            if specialRecordCount is not None:
                index += specialRecordCount + 1
                continue

            epochInfo = RinexUtils.ParseVisibilityEpoch(
                currentLine
            )

            if epochInfo is None:
                index += 1
                continue

            epochDate = epochInfo.EpochDate
            epochKey = epochInfo.Formatted
            satelliteCount = epochInfo.SatelliteCount

            if epochKey not in outputEpochSet:
                index += satelliteCount + 1
                continue

            (
                ephemeridesByPRN,
                glonassEphemeridesByPRN,
            ) = (
                GnssVisibilityWorkflowMixin
                ._load_visibility_navigation(
                    mapper,
                    epochDate,
                    navigationCache,
                )
            )

            for satelliteIndex in range(
                index + 1,
                min(
                    index + satelliteCount + 1,
                    len(rinexFileContent),
                ),
            ):
                satelliteLine = rinexFileContent[
                    satelliteIndex
                ]

                payload = (
                    satelliteLine[3:]
                    if len(satelliteLine) > 3
                    else ""
                )

                if (
                    not satelliteLine.strip()
                    or len(satelliteLine) < 3
                    or any(
                        character.isalpha()
                        for character in payload
                    )
                ):
                    continue

                rawPrn = satelliteLine[0:3]

                try:
                    prn = (
                        rawPrn[0]
                        + f"{int(rawPrn[1:].strip()):02d}"
                    )
                except (ValueError, IndexError):
                    continue

                if antex_prns is not None and prn not in antex_prns:
                    continue

                (
                    satelliteType,
                    beidouBlock,
                ) = (
                    GnssVisibilityWorkflowMixin
                    ._classify_visibility_satellite(
                        prn,
                        epochDate,
                        dateRanges,
                    )
                )

                if satelliteType not in systems:
                    continue

                if (
                    frequencyMode
                    and not FrequencyHandler.satellite_is_visible(
                        satelliteLine,
                        prn,
                        satelliteType,
                        beidouBlock,
                        headerObservationTypes,
                        userObservationTypes,
                    )
                ):
                    continue

                satellitePosition = (
                    GnssVisibilityWorkflowMixin
                    ._satellite_xyz_for_pdop(
                        prn,
                        epochDate,
                        beidouBlock,
                        ephemeridesByPRN,
                        glonassEphemeridesByPRN,
                    )
                )

                if satellitePosition is None:
                    continue

                if cutoffMode:
                    elevation = (
                        calculateCutOff.calculate(
                            satellitePosition[0],
                            satellitePosition[1],
                            satellitePosition[2],
                            receiverPosition[0],
                            receiverPosition[1],
                            receiverPosition[2],
                            epochDate,
                            prn,
                        )
                    )

                    if elevation < float(cutoff):
                        continue

                satellitePositionsByEpoch[
                    epochKey
                ][satelliteType].append(
                    satellitePosition
                )

            index += satelliteCount + 1

        pdopSeries: dict[
            str,
            list[float],
        ] = {
            system: []
            for system in systems
        }

        if len(systems) > 1:
            pdopSeries["+".join(systems)] = []

        for epoch in normalizedOutputEpochs:
            epochSystems = (
                satellitePositionsByEpoch[epoch]
            )

            for system in systems:
                pdopSeries[system].append(
                    GnssVisibilityWorkflowMixin
                    ._compute_geometry_pdop(
                        receiverPosition,
                        epochSystems[system],
                    )
                )

            if len(systems) > 1:
                combinedPositions: list[
                    tuple[float, float, float]
                ] = []

                for system in systems:
                    combinedPositions.extend(
                        epochSystems[system]
                    )

                pdopSeries[
                    "+".join(systems)
                ].append(
                    GnssVisibilityWorkflowMixin
                    ._compute_geometry_pdop(
                        receiverPosition,
                        combinedPositions,
                    )
                )

        return pdopSeries

    @staticmethod
    def _visibility_time_axis(
        epochs: list[datetime],
        max_intervals: int = 6,
    ) -> tuple[datetime, datetime, list[datetime], list[str], str]:
        """Return the X-axis limits, ticks, tick labels and span text.

        The epoch-wise output lists every observation epoch of the RINEX, so
        its first and last epochs are the RINEX start and end times.
        """
        axis = rinex_time_axis(min(epochs), max(epochs), max_intervals)
        return axis.start, axis.end, axis.ticks, axis.labels, axis.span_text

    @staticmethod
    def _visibility_gap_series(
        epochs: list[datetime],
        values: list[float],
    ) -> tuple[list[datetime], list[float], list[datetime], list[float]]:
        """Break a series at missing RINEX epochs so gaps plot as blank.

        A gap is a step longer than 1.5 x the nominal (median) epoch interval.
        A NaN point is inserted inside each gap, which ends the plotted line
        there. Epochs with no neighbour on either side would be invisible as
        a line, so they are also returned separately to be drawn as dots.
        """
        if len(epochs) < 2:
            return list(epochs), list(values), list(epochs), list(values)

        steps = sorted(
            (later - earlier).total_seconds()
            for earlier, later in zip(epochs, epochs[1:])
            if later > earlier
        )
        nominal = steps[(len(steps) - 1) // 2] if steps else 0.0
        limit = nominal * 1.5 if nominal > 0.0 else math.inf

        gap_after = [
            (later - earlier).total_seconds() > limit
            for earlier, later in zip(epochs, epochs[1:])
        ] + [True]

        times: list[datetime] = []
        plotted: list[float] = []
        isolated_times: list[datetime] = []
        isolated_values: list[float] = []
        gap_before = True
        for index, (epoch, value) in enumerate(zip(epochs, values)):
            times.append(epoch)
            plotted.append(value)
            last = index == len(epochs) - 1
            if gap_before and gap_after[index]:
                isolated_times.append(epoch)
                isolated_values.append(value)
            if gap_after[index] and not last:
                times.append(epoch + (epochs[index + 1] - epoch) / 2)
                plotted.append(math.nan)
            gap_before = gap_after[index]
        return times, plotted, isolated_times, isolated_values

    @staticmethod
    def _write_visibility_pdf(
        pdfPath: Path,
        rinexName: str,
        mode: str,
        epochs: list[datetime],
        systems: list[str],
        counts: dict[str, list[int]],
        pdopSeries: dict[str, list[float]],
    ) -> None:
        from matplotlib.backends.backend_pdf import PdfPages
        from matplotlib.figure import Figure
        from matplotlib.ticker import MaxNLocator

        countPlotSeries: list[
            tuple[str, list[int]]
        ] = [
            (
                system + "-only",
                counts[system],
            )
            for system in systems
        ]

        combinedName = "+".join(systems)

        if len(systems) > 1:
            combinedCounts = [
                sum(
                    counts[system][index]
                    for system in systems
                )
                for index in range(len(epochs))
            ]

            countPlotSeries.append(
                (
                    combinedName,
                    combinedCounts,
                )
            )

        pdopPlotSeries: list[
            tuple[str, list[float]]
        ] = [
            (
                system + "-only PDOP",
                pdopSeries.get(
                    system,
                    [0.0] * len(epochs),
                ),
            )
            for system in systems
        ]

        if len(systems) > 1:
            pdopPlotSeries.append(
                (
                    combinedName + " PDOP",
                    pdopSeries.get(
                        combinedName,
                        [0.0] * len(epochs),
                    ),
                )
            )

        maximumCount = max(
            max(values, default=0)
            for _, values in countPlotSeries
        )
        countYMaximum = max(
            1,
            maximumCount,
        )

        # Use one common PDOP scale for every PDOP panel belonging to
        # this RINEX.  The ceiling follows the largest finite epoch-wise
        # PDOP among all displayed individual/combined series, but is
        # never allowed to exceed 50.  Keep a non-zero axis range when
        # every epoch has PDOP = 0.
        finitePdopValues = [
            float(value)
            for _, values in pdopPlotSeries
            for value in values
            if math.isfinite(float(value))
        ]
        maximumPdop = max(
            finitePdopValues,
            default=0.0,
        )
        pdopYMaximum = max(
            1.0,
            min(maximumPdop, 50.0),
        )

        # The X axis spans exactly the RINEX observation period. The
        # epoch-wise output lists every observation epoch of the RINEX
        # (zero-count epochs included), so its first and last epochs are
        # the RINEX start and end times.
        (
            axisStart,
            axisEnd,
            timeTicks,
            timeTickLabels,
            spanText,
        ) = GnssVisibilityWorkflowMixin._visibility_time_axis(epochs)

        def makeFigure(
            plotSeries,
            pageTitle: str,
            plotKinds: list[str],
        ) -> Figure:
            numberOfPlots = len(plotSeries)
            numberOfColumns = (
                1
                if numberOfPlots == 1
                else 2
            )
            numberOfRows = math.ceil(
                numberOfPlots
                / numberOfColumns
            )
            compactLayout = numberOfPlots >= 6
            titleFontSize = (
                11 if compactLayout else 12
            )
            axisLabelFontSize = (
                10 if compactLayout else 11
            )
            tickFontSize = (
                9 if compactLayout else 10
            )

            figure = Figure(
                figsize=(11.69, 8.27),
                constrained_layout=True,
            )
            axes = figure.subplots(
                numberOfRows,
                numberOfColumns,
                sharex=True,
                squeeze=False,
            )
            flatAxes = list(axes.flat)

            for axis, (
                title,
                values,
            ), plotKind in zip(
                flatAxes,
                plotSeries,
                plotKinds,
            ):
                # Missing RINEX epochs stay blank instead of being bridged.
                (
                    gapTimes,
                    gapValues,
                    isolatedTimes,
                    isolatedValues,
                ) = GnssVisibilityWorkflowMixin._visibility_gap_series(
                    epochs,
                    values,
                )
                (line,) = axis.plot(
                    gapTimes,
                    gapValues,
                    linewidth=1.5,
                )
                if isolatedTimes:
                    axis.plot(
                        isolatedTimes,
                        isolatedValues,
                        linestyle="none",
                        marker=".",
                        markersize=3,
                        color=line.get_color(),
                    )
                axis.set_title(
                    title,
                    fontsize=titleFontSize,
                    fontweight="bold",
                )

                if plotKind == "pdop":
                    axis.set_ylabel(
                        "PDOP",
                        fontsize=axisLabelFontSize,
                        fontweight="bold",
                    )
                    axis.set_ylim(
                        0,
                        pdopYMaximum,
                    )
                    axis.yaxis.set_major_locator(
                        MaxNLocator(nbins=5)
                    )

                    finiteValues = [
                        float(value)
                        for value in values
                        if math.isfinite(float(value))
                    ]
                    averagePdop = (
                        sum(finiteValues)
                        / len(finiteValues)
                        if finiteValues
                        else 0.0
                    )
                    axis.text(
                        0.98,
                        0.95,
                        f"Average PDOP: {averagePdop:.2f}",
                        transform=axis.transAxes,
                        ha="right",
                        va="top",
                        fontsize=tickFontSize,
                        fontweight="bold",
                        bbox={
                            "boxstyle": "round,pad=0.25",
                            "facecolor": "white",
                            "alpha": 0.75,
                            "edgecolor": "none",
                        },
                    )

                else:
                    axis.set_ylabel(
                        "Satellite numbers",
                        fontsize=axisLabelFontSize,
                        fontweight="bold",
                    )
                    axis.set_ylim(
                        0,
                        countYMaximum,
                    )
                    axis.yaxis.set_major_locator(
                        MaxNLocator(integer=True)
                    )

                axis.grid(
                    True,
                    linestyle="--",
                    alpha=0.4,
                )

                axis.set_xlim(
                    axisStart,
                    axisEnd,
                )
                axis.set_xticks(timeTicks)
                axis.set_xticklabels(
                    timeTickLabels,
                    fontsize=tickFontSize,
                )

                # sharex=True suppresses upper-row labels by default;
                # every satellite-count and PDOP panel must show time.
                axis.tick_params(
                    axis="x",
                    labelbottom=True,
                    labelsize=tickFontSize,
                )
                axis.tick_params(
                    axis="y",
                    labelsize=tickFontSize,
                )
                for label in axis.get_xticklabels() + axis.get_yticklabels():
                    label.set_fontweight("bold")
                axis.set_xlabel(
                    X_AXIS_LABEL,
                    fontsize=axisLabelFontSize,
                    fontweight="bold",
                )

            for axis in flatAxes[numberOfPlots:]:
                axis.set_visible(False)

            figure.suptitle(
                rinexName + "\n" + spanText,
                fontsize=12,
                fontweight="bold",
            )
            return figure

        with PdfPages(pdfPath) as pdf:
            if len(systems) > 2:
                countFigure = makeFigure(
                    countPlotSeries,
                    "Satellite numbers",
                    ["count"]
                    * len(countPlotSeries),
                )
                pdf.savefig(countFigure)

                pdopFigure = makeFigure(
                    pdopPlotSeries,
                    "Geometry-only unweighted PDOP",
                    ["pdop"]
                    * len(pdopPlotSeries),
                )
                pdf.savefig(pdopFigure)

            else:
                mixedSeries = (
                    countPlotSeries
                    + pdopPlotSeries
                )
                mixedKinds = (
                    ["count"]
                    * len(countPlotSeries)
                    + ["pdop"]
                    * len(pdopPlotSeries)
                )
                mixedFigure = makeFigure(
                    mixedSeries,
                    "Satellite numbers + geometry-only unweighted PDOP",
                    mixedKinds,
                )
                pdf.savefig(mixedFigure)

    def generateVisibilityPlots_Click(self) -> None:
        if self._is_processing:
            QMessageBox.information(
                self,
                "GNSS Visibility",
                "Wait until GNSS Visibility processing finishes.",
            )
            return

        selectedRows = sorted(
            {
                row.row()
                for row in self.file_table.selectionModel().selectedRows()
            }
        )

        if not selectedRows:
            QMessageBox.information(
                self,
                "GNSS Visibility",
                "Select at least one processed RINEX file.",
            )
            return

        mode = self._get_selected_visibility_mode()

        if not mode:
            QMessageBox.warning(
                self,
                "GNSS Visibility",
                "Select a GNSS Visibility scan option first.",
            )
            return

        paths = [gVar.importedFilesPaths[row] for row in selectedRows
                 if row < len(gVar.importedFilesPaths)]
        try:
            antex_prns = self._load_visibility_antex_prns()
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "ATX Error", str(error))
            return
        if not ensure_imported_observations(self, paths):
            return

        progress = QProgressDialog(self)
        progress.setWindowTitle(
            "Generating GNSS Visibility Plots"
        )
        progress.setLabelText(
            "Preparing GNSS Visibility plots..."
        )
        progress.setRange(
            0,
            len(selectedRows),
        )
        progress.setValue(0)
        progress.setCancelButton(None)
        progress.setMinimumDuration(0)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.show()

        self.visibility_plot_button.setEnabled(False)
        QApplication.processEvents()

        generated: list[Path] = []
        problems: list[str] = []
        multicorePlots = self.visibility_multicore_checkbox.isChecked()
        plotPool = None
        plotJobs: list[tuple[str, str, str, list, dict, frozenset[str] | None]] = []
        plotFutures = []

        try:
            self._cancel_event.clear()

            for number, row in enumerate(
                selectedRows,
                1,
            ):
                if row >= len(gVar.importedFilesPaths):
                    continue

                rinexFile = Path(
                    gVar.importedFilesPaths[row]
                )
                outputDir = rinexFile.parent / mode
                outputFile = self._visibility_epoch_output_path(rinexFile, mode)

                progress.setLabelText(
                    "Generating "
                    + rinexFile.name
                    + " ("
                    + str(number)
                    + "/"
                    + str(len(selectedRows))
                    + ")..."
                )
                QApplication.processEvents()

                if not outputFile.is_file():
                    problems.append(
                        rinexFile.name
                        + ": "
                        + outputFile.name
                        + " was not found in "
                        + mode
                        + ". Process this RINEX with the currently selected scan option first."
                    )
                    progress.setValue(number)
                    continue

                temporaryPath: Path | None = None

                try:
                    epoch_keys = []
                    epochs, systems, counts = (
                        self._read_visibility_plot_data(
                            outputFile, epoch_keys=epoch_keys
                        )
                    )

                    cutoff = None
                    if mode in (
                        "PRN+Cutoff",
                        "Frequency+Cutoff",
                    ):
                        cutoff = (
                            self._read_visibility_cutoff(
                                outputFile
                            )
                        )

                    # PDOP always needs satellite ECEF coordinates, even
                    # when the Visibility processing mode itself did not
                    # require an elevation cut-off. Prepare broadcast files
                    # for every date actually present in this output.
                    navigationDates = sorted(
                        {
                            datetime(
                                epoch.year,
                                epoch.month,
                                epoch.day,
                            )
                            for epoch in epochs
                        }
                    )
                    progress.setLabelText(
                        "Preparing broadcast navigation files for "
                        + rinexFile.name
                        + "..."
                    )
                    QApplication.processEvents()
                    asyncio.run(
                        self.handleSp3(
                            str(rinexFile.parent),
                            navigationDates,
                        )
                    )

                    progress.setLabelText(
                        "Computing geometry-only PDOP for "
                        + rinexFile.name
                        + " ("
                        + str(number)
                        + "/"
                        + str(len(selectedRows))
                        + ")..."
                    )
                    QApplication.processEvents()

                    pdfPath = outputDir / (rinexFile.name + ".gnss_visibility_satellite_count_plots.pdf")
                    if multicorePlots:
                        # Queue jobs only after the required navigation files
                        # have been prepared. No processes start until every
                        # selected RINEX has completed navigation preparation.
                        plotJobs.append((
                            str(rinexFile), mode, str(pdfPath),
                            list(self.atx_date_ranges),
                            FrequencyData.GetAllFrequencies(),
                            antex_prns,
                        ))
                    else:
                        pdopSeries = (
                            self._compute_visibility_pdop_series(
                                rinexFile,
                                mode,
                                epoch_keys,
                                systems,
                                cutoff,
                                list(self.atx_date_ranges),
                                antex_prns,
                            )
                        )

                        pdfPath = (
                            outputDir
                            / (
                                rinexFile.name
                                + ".gnss_visibility_satellite_count_plots.pdf"
                            )
                        )
                        temporaryPath = pdfPath.with_suffix(
                            ".pdf.tmp"
                        )

                        self._write_visibility_pdf(
                            temporaryPath,
                            rinexFile.name,
                            mode,
                            epochs,
                            systems,
                            counts,
                            pdopSeries,
                        )
                        temporaryPath.replace(pdfPath)
                        generated.append(pdfPath)

                except Exception as ex:
                    if temporaryPath is not None:
                        temporaryPath.unlink(
                            missing_ok=True
                        )

                    problems.append(
                        rinexFile.name
                        + ": "
                        + str(ex)
                    )

                progress.setValue(number)
                QApplication.processEvents()

            if plotJobs:
                plotWorkers = min(
                    len(plotJobs), max(1, (os.cpu_count() or 1) - 1)
                )
                plotPool = ProcessPoolExecutor(
                    max_workers=plotWorkers,
                    mp_context=multiprocessing.get_context("spawn"),
                )
                plotFutures = [
                    (Path(rinex).name, plotPool.submit(
                        _visibility_pdf_process, rinex, plotMode,
                        pdf, dateRanges, frequencyMap, prns,
                    ))
                    for rinex, plotMode, pdf, dateRanges, frequencyMap, prns in plotJobs
                ]

            for name, future in plotFutures:
                progress.setLabelText("Finishing PDF for " + name + "...")
                QApplication.processEvents()
                try:
                    generated.append(Path(future.result()))
                except Exception as ex:
                    problems.append(name + ": " + str(ex))

        finally:
            if plotPool is not None:
                plotPool.shutdown(wait=True, cancel_futures=True)
            release_imported_observations(self)
            progress.close()
            self.visibility_plot_button.setEnabled(True)

        if generated and not problems:
            QMessageBox.information(
                self,
                "GNSS Visibility",
                "GNSS Visibility PDF plot(s) created successfully in the selected scan-option folder.",
            )

        elif generated:
            QMessageBox.warning(
                self,
                "GNSS Visibility",
                "Some PDFs were created, but others could not be plotted:\n\n"
                + "\n".join(problems),
            )

        else:
            QMessageBox.warning(
                self,
                "GNSS Visibility",
                "No GNSS Visibility PDF was created.\n\n"
                + "\n".join(problems),
            )

    def selectAtxFile_Click(self) -> None:
        if self._is_processing:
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
    def GetSystemCode(
        systemName: str,
    ) -> str:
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
        item = self.file_table.item(
            row,
            2,
        )

        if item is None:
            item = QTableWidgetItem()
            self.file_table.setItem(
                row,
                2,
                item,
            )

        item.setText(status)

        if status == "Waiting":
            color = QColor("tomato")

        elif status == "Working":
            color = QColor("green")

        elif status == "Finished":
            color = QColor("wheat")

        elif status in (
            "Error",
            "File Error",
        ):
            color = QColor("red")

        elif status == "Canceled":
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

    def _queue_visibility_percent(self, row: int, percent: int) -> None:
        """Worker-thread side: keep only the latest percentage of each row."""
        with self._visibility_state_lock:
            self._visibility_percent_updates[row] = percent

    def _apply_visibility_percents(self) -> None:
        """Show worker percentages; a row never moves backwards (e.g. after 100%)."""
        with self._visibility_state_lock:
            updates = dict(self._visibility_percent_updates)
            self._visibility_percent_updates.clear()
        array = self._visibility_progress_array
        if array is not None:
            for row in range(min(len(array), self.file_table.rowCount())):
                updates[row] = max(updates.get(row, 0), array[row])
        for row, percent in updates.items():
            if percent > self._visibility_shown_percent.get(row, 0):
                self._visibility_shown_percent[row] = percent
                self._set_progress_cell(row, f"{percent}%")

    def _clear_other_visibility_tables(
        self,
    ) -> None:
        window = self.window()

        for attributeName in (
            "carrier_to_noise_tab",
            "cycle_slip_tab",
        ):
            tab = getattr(
                window,
                attributeName,
                None,
            )

            if (
                tab is not None
                and hasattr(tab, "file_table")
            ):
                tab.file_table.setRowCount(0)

    def ImportRinexFiles(self) -> None:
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
        self._clear_other_visibility_tables()

        self.file_table.setRowCount(0)
        gVar.importedFilesPaths.clear()
        gVar.allEpochStartsOfFiles.clear()

        for filePath in files:
            rinexVersion = zUtil.GetRinexVersion(
                filePath
            )

            if (
                rinexVersion < 3.0
                or rinexVersion >= 5.0
            ):
                continue

            startEpoch = zUtil.GetFirstEpochFromFile(
                filePath
            )

            if startEpoch is not None:
                startEpochDisplay = (
                    startEpoch.strftime(
                        "%Y-%m-%d %H:%M:%S"
                    )
                )
                status = "Waiting"

                if (
                    startEpoch
                    not in gVar.allEpochStartsOfFiles
                ):
                    gVar.allEpochStartsOfFiles.append(
                        startEpoch
                    )

            else:
                startEpochDisplay = (
                    "N/A - Check File"
                )
                status = "Error"

            row = self.file_table.rowCount()
            self.file_table.insertRow(row)

            self.file_table.setItem(
                row,
                0,
                QTableWidgetItem(
                    Path(filePath).name
                ),
            )

            self.file_table.setItem(
                row,
                1,
                QTableWidgetItem(
                    startEpochDisplay
                ),
            )

            self.file_table.setItem(
                row,
                2,
                QTableWidgetItem(status),
            )

            self._set_status_cell(
                row,
                status,
            )
            self._set_progress_cell(row, "0%")

            gVar.importedFilesPaths.append(
                filePath
            )

    def button5_Click(self) -> None:
        if self._is_processing:
            return

        release_imported_observations(self)
        gVar.importedFilesPaths.clear()
        gVar.allEpochStartsOfFiles.clear()
        self.file_table.setRowCount(0)

    def button4_Click(self) -> None:
        if self._is_processing:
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
                    "ATX data not loaded. Select a valid ANTEX "
                    ".atx file before processing."
                ),
            )
            return

        self.userSelectedSys2.clear()

        for itemName in (
            self.gnss_selector.selected_systems()
        ):
            systemCode = self.GetSystemCode(
                itemName
            )

            if systemCode:
                self.userSelectedSys2.append(
                    systemCode
                )

        if self.prn_only_radio.isChecked():
            self._visibility_mode = "PRN-Only"

        elif self.prn_cutoff_radio.isChecked():
            try:
                self._visibility_cutoff_input = int(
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

            self._visibility_mode = "PRN+Cutoff"

        elif self.frequency_radio.isChecked():
            self._visibility_mode = "Frequency-Only"

        elif self.frequency_cutoff_radio.isChecked():
            try:
                self._visibility_cutoff_input = int(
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

            self._visibility_mode = "Frequency+Cutoff"

        else:
            return

        try:
            self._visibility_antex_prns = self._load_visibility_antex_prns()
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "ATX Error", str(error))
            return

        if not ensure_imported_observations(self, gVar.importedFilesPaths):
            return
        self._cancel_event.clear()
        # A new run replaces every earlier per-file percentage.
        with self._visibility_state_lock:
            self._visibility_percent_updates.clear()
        self._visibility_progress_array = None
        self._visibility_shown_percent.clear()
        for row in range(self.file_table.rowCount()):
            self._set_progress_cell(row, "0%")
        self._visibility_multicore_enabled = self.visibility_multicore_checkbox.isChecked()
        self.visibility_multicore_checkbox.setEnabled(False)
        self._is_processing = True

        self.start_button.setEnabled(False)
        self.atx_button.setEnabled(False)
        self.visibility_plot_button.setEnabled(False)
        self.start_button.setText(
            "Processing..."
        )
        self.terminate_button.setEnabled(True)

        self._visibility_current_index = 0
        self._visibility_current_file = ""

        self._set_background_state(
            0,
            "",
        )

        self._visibility_executor = (
            ThreadPoolExecutor(
                max_workers=1
            )
        )

        if self._visibility_mode in (
            "PRN+Cutoff",
            "Frequency+Cutoff",
        ):
            self._visibility_phase = (
                "navigation"
            )

            self._visibility_future = (
                self._visibility_executor.submit(
                    self._prepare_navigation_files
                )
            )

        else:
            self._visibility_phase = "files"
            self._start_next_visibility_file()

        self._visibility_timer.start()

    def _set_background_state(
        self,
        progress: int | None = None,
        message: str | None = None,
    ) -> None:
        with self._visibility_state_lock:
            if progress is not None:
                self._background_progress_value = (
                    max(
                        0,
                        min(
                            100,
                            int(progress),
                        ),
                    )
                )

            if message is not None:
                self._background_current_process = (
                    message
                )

    def _poll_background_state(self) -> None:
        # The tab shows progress only in the file table's Progress column.
        self._apply_visibility_percents()

    def _start_next_visibility_file(
        self,
    ) -> None:
        if self._cancel_event.is_set():
            self._finish_visibility_processing(
                canceled=True
            )
            return

        if (
            self._visibility_current_index
            >= len(gVar.importedFilesPaths)
        ):
            self._finish_visibility_processing(
                canceled=False
            )
            return

        if self._visibility_multicore_enabled:
            if not self._visibility_multicore_futures:
                if self._visibility_executor is not None:
                    self._visibility_executor.shutdown(wait=False, cancel_futures=True)
                workers = min(
                    len(gVar.importedFilesPaths),
                    max(1, (os.cpu_count() or 1) - 1),
                )
                context = multiprocessing.get_context("spawn")
                self._visibility_process_cancel_event = ProcessStopFlag(context)
                self._visibility_progress_array = context.RawArray(
                    "i", len(gVar.importedFilesPaths),
                )
                self._visibility_executor = ProcessPoolExecutor(
                    max_workers=workers,
                    mp_context=context,
                    initializer=_initialize_visibility_process,
                    initargs=(
                        self._visibility_process_cancel_event,
                        self._visibility_progress_array,
                    ),
                )
                self._visibility_multicore_futures = [
                    self._visibility_executor.submit(
                        _visibility_scan_process, path, self._visibility_mode,
                        self._visibility_cutoff_input, list(self.userSelectedSys2),
                        list(self.atx_date_ranges), FrequencyData.GetAllFrequencies(),
                        self._visibility_antex_prns, row,
                    ) for row, path in enumerate(gVar.importedFilesPaths)
                ]
                for row in range(len(self._visibility_multicore_futures)):
                    self._set_status_cell(row, "Working")
            self._visibility_future = self._visibility_multicore_futures[self._visibility_current_index]
            self._set_background_state(
                int(100 * self._visibility_current_index / max(1, len(self._visibility_multicore_futures))),
                Path(gVar.importedFilesPaths[self._visibility_current_index]).name,
            )
            return

        index = self._visibility_current_index
        filePath = gVar.importedFilesPaths[
            index
        ]

        self._visibility_current_file = filePath

        self._set_status_cell(
            index,
            "Working",
        )

        self._set_background_state(
            0,
            Path(filePath).name,
        )

        if self._visibility_executor is None:
            raise RuntimeError(
                "GNSS visibility executor is not initialized."
            )

        def progress(percent: int, row: int = index) -> None:
            self._queue_visibility_percent(row, percent)

        if self._visibility_mode == "PRN-Only":
            self._visibility_future = (
                self._visibility_executor.submit(
                    self._run_basic_handler,
                    filePath,
                    progress,
                )
            )

        elif self._visibility_mode == "PRN+Cutoff":
            self._visibility_future = (
                self._visibility_executor.submit(
                    self._run_basic_cutoff_handler,
                    filePath,
                    progress,
                )
            )

        elif self._visibility_mode == "Frequency-Only":
            self._visibility_future = (
                self._visibility_executor.submit(
                    self._run_frequency_handler,
                    filePath,
                    progress,
                )
            )

        elif self._visibility_mode == "Frequency+Cutoff":
            self._visibility_future = (
                self._visibility_executor.submit(
                    self._run_frequency_cutoff_handler,
                    filePath,
                    progress,
                )
            )

    def _run_basic_handler(
        self,
        filePath: str,
        progress=None,
    ) -> list[str]:
        return asyncio.run(
            BasicHandler.Run(
                filePath,
                list(self.userSelectedSys2),
                self._cancel_event,
                dateRanges=list(
                    self.atx_date_ranges
                ),
                antex_prns=self._visibility_antex_prns,
                progress=progress,
            )
        )

    def _run_basic_cutoff_handler(
        self,
        filePath: str,
        progress=None,
    ) -> list[str]:
        return asyncio.run(
            BasicCutoffHandler.Run(
                filePath,
                self._visibility_cutoff_input,
                list(self.userSelectedSys2),
                False,
                self._cancel_event,
                dateRanges=list(
                    self.atx_date_ranges
                ),
                antex_prns=self._visibility_antex_prns,
                progress=progress,
            )
        )

    def _run_frequency_handler(
        self,
        filePath: str,
        progress=None,
    ) -> list[str]:
        return asyncio.run(
            FrequencyHandler.Run(
                filePath,
                list(self.userSelectedSys2),
                self._cancel_event,
                dateRanges=list(
                    self.atx_date_ranges
                ),
                antex_prns=self._visibility_antex_prns,
                progress=progress,
            )
        )

    def _run_frequency_cutoff_handler(
        self,
        filePath: str,
        progress=None,
    ) -> list[str]:
        return asyncio.run(
            FrequencyCutoffHandler.Run(
                filePath,
                self._visibility_cutoff_input,
                list(self.userSelectedSys2),
                False,
                self._cancel_event,
                dateRanges=list(
                    self.atx_date_ranges
                ),
                antex_prns=self._visibility_antex_prns,
                progress=progress,
            )
        )

    def _prepare_navigation_files(
        self,
    ) -> NavigationPreparationResult:
        return asyncio.run(
            self.EnsureNavigationFilesForImportedFilesAsync(
                list(
                    gVar.importedFilesPaths
                )
            )
        )

    async def EnsureNavigationFilesForImportedFilesAsync(
        self,
        rinexFilePaths: list[str],
    ) -> NavigationPreparationResult:
        datesByFolder: dict[
            str,
            tuple[
                str,
                list[datetime],
            ],
        ] = {}

        for filePath in (
            rinexFilePaths or []
        ):
            if self._cancel_event.is_set():
                raise ProcessingCanceled()

            if (
                not filePath.strip()
                or not Path(
                    filePath
                ).is_file()
            ):
                continue

            folder = str(
                Path(filePath).parent
            )

            if not folder.strip():
                continue

            firstEpoch = (
                zUtil.GetFirstEpochFromFile(
                    filePath
                )
            )

            if firstEpoch is None:
                continue

            key = folder.casefold()

            if key not in datesByFolder:
                datesByFolder[key] = (
                    folder,
                    [],
                )

            dates = datesByFolder[key][1]
            date = datetime(
                firstEpoch.year,
                firstEpoch.month,
                firstEpoch.day,
            )

            if date not in dates:
                dates.append(date)

        if len(datesByFolder) == 0:
            self._set_background_state(
                0,
                (
                    "No epoch dates found for "
                    "navigation download."
                ),
            )

            return NavigationPreparationResult(
                FailedDownloads=[]
            )

        failedDownloads: list[
            CurlDownloadResult
        ] = []

        for _, (
            folder,
            dates,
        ) in datesByFolder.items():
            if self._cancel_event.is_set():
                raise ProcessingCanceled()

            result = await self.handleSp3(
                folder,
                dates,
            )

            failedDownloads.extend(
                result.FailedDownloads
            )

        return NavigationPreparationResult(
            FailedDownloads=(
                failedDownloads
            )
        )

    async def handleSp3(
        self,
        rinexFolder: str,
        epochStarts: list[datetime],
    ) -> NavigationPreparationResult:
        orbitFolderPath = (
            Path(rinexFolder)
            / "navdata"
        )
        orbitFolderPath.mkdir(
            parents=True,
            exist_ok=True,
        )

        nonAvailableSp3Dates = sorted(
            {
                datetime(
                    epoch.year,
                    epoch.month,
                    epoch.day,
                )
                for epoch in (
                    epochStarts or []
                )
            }
        )

        self.RemoveAvailableNavigationEpochs(
            nonAvailableSp3Dates,
            str(orbitFolderPath),
        )

        if len(nonAvailableSp3Dates) == 0:
            self._set_background_state(
                100,
                "Navigation files already available.",
            )

            return NavigationPreparationResult(
                FailedDownloads=[]
            )

        maxConcurrentDownloads = 5
        semaphore = asyncio.Semaphore(
            maxConcurrentDownloads
        )
        downloadTasks = []

        fileProgress: dict[str, int] = {}
        progressLock = threading.Lock()

        def UpdateTotalProgress() -> None:
            with progressLock:
                total = sum(
                    fileProgress.values()
                )
                count = len(fileProgress)
                overallProgress = (
                    total // count
                    if count > 0
                    else 0
                )

            self._set_background_state(
                overallProgress,
                None,
            )

        for date in nonAvailableSp3Dates:
            if self._cancel_event.is_set():
                raise ProcessingCanceled()

            fileName = (
                self.GetBroadcastNavigationFileName(
                    date
                )
            )
            fileUrl = (
                self.GetBroadcastNavigationUrl(
                    date
                )
            )

            outputFilePathGz = (
                orbitFolderPath
                / fileName
            )
            outputFilePathRnx = Path(
                str(outputFilePathGz)[:-3]
            )

            fileProgress[fileName] = 0

            gzExistsValid = (
                outputFilePathGz.is_file()
                and outputFilePathGz.stat().st_size > 0
            )

            rnxExistsValid = (
                outputFilePathRnx.is_file()
                and outputFilePathRnx.stat().st_size > 0
            )

            if (
                gzExistsValid
                or rnxExistsValid
            ):
                self._set_background_state(
                    None,
                    (
                        "Navigation file exists, skipped: "
                        + fileName
                    ),
                )

                fileProgress[fileName] = 100
                UpdateTotalProgress()

            else:
                self._set_background_state(
                    None,
                    (
                        "Downloading navigation file: "
                        + fileName
                    ),
                )

                def reportProgress(
                    progress: int,
                    currentFileName: str = fileName,
                ) -> None:
                    with progressLock:
                        fileProgress[
                            currentFileName
                        ] = progress

                    UpdateTotalProgress()

                downloadTasks.append(
                    CurlDownloader
                    .DownloadFileWithCurlAsync(
                        fileUrl,
                        str(orbitFolderPath),
                        fileName,
                        semaphore,
                        reportProgress,
                        self._cancel_event,
                    )
                )

        if downloadTasks:
            downloadResults = await asyncio.gather(
                *downloadTasks
            )
        else:
            downloadResults = []

        if self._cancel_event.is_set():
            raise ProcessingCanceled()

        failedDownloads = [
            result
            for result in downloadResults
            if not result.Succeeded
        ]

        self._set_background_state(
            100,
            None,
        )

        gzSp3Files = [
            path
            for path in orbitFolderPath.iterdir()
            if (
                path.is_file()
                and path.suffix.casefold()
                == ".gz"
            )
        ]

        self._set_background_state(
            0,
            "Extracting navigation files",
        )

        extractedCount = 0

        for gzFile in gzSp3Files:
            if self._cancel_event.is_set():
                raise ProcessingCanceled()

            extractedFile = (
                orbitFolderPath
                / gzFile.stem
            )

            try:
                with gzip.open(
                    gzFile,
                    "rb",
                ) as original:
                    with open(
                        extractedFile,
                        "wb",
                    ) as decompressed:
                        while True:
                            if self._cancel_event.is_set():
                                raise ProcessingCanceled()

                            block = original.read(
                                1024 * 1024
                            )

                            if not block:
                                break

                            decompressed.write(
                                block
                            )

                gzFile.unlink()
                extractedCount += 1

                if gzSp3Files:
                    progress = int(
                        extractedCount
                        * 100
                        / len(gzSp3Files)
                    )
                else:
                    progress = 100

                self._set_background_state(
                    progress,
                    (
                        "Extracted: "
                        + gzFile.name
                    ),
                )

            except ProcessingCanceled:
                raise

            except Exception as ex:
                print(
                    "Error processing "
                    + str(gzFile)
                    + ": "
                    + str(ex)
                )

        if failedDownloads:
            self._set_background_state(
                self._background_progress_value,
                (
                    "Navigation download failed for "
                    + str(
                        len(failedDownloads)
                    )
                    + " file(s)."
                ),
            )

        else:
            self._set_background_state(
                100,
                "Navigation files ready.",
            )

        return NavigationPreparationResult(
            FailedDownloads=(
                failedDownloads
            )
        )

    def RemoveAvailableSp3Epochs(
        self,
        epochsList: list[datetime],
        rinexFolder: str,
    ) -> None:
        self.RemoveAvailableNavigationEpochs(
            epochsList,
            rinexFolder,
        )

    @staticmethod
    def RemoveAvailableNavigationEpochs(
        epochsList: list[datetime],
        navFolder: str,
    ) -> None:
        if epochsList is None:
            return

        folder = Path(navFolder)

        if not folder.is_dir():
            return

        coveredDates: set[datetime] = set()

        navigationFiles = [
            path
            for path in folder.iterdir()
            if (
                path.is_file()
                and path.suffix.casefold()
                == ".rnx"
            )
        ]

        for navFile in navigationFiles:
            if navFile.stat().st_size <= 0:
                continue

            date = (
                GnssVisibilityWorkflowMixin
                .TryGetNavigationDateFromFileName(
                    navFile.name
                )
            )

            if date is not None:
                coveredDates.add(date)

        epochsList[:] = [
            epoch
            for epoch in epochsList
            if datetime(
                epoch.year,
                epoch.month,
                epoch.day,
            )
            not in coveredDates
        ]

    @staticmethod
    def GetBroadcastNavigationFileName(
        date: datetime,
    ) -> str:
        dayOfYear = date.timetuple().tm_yday

        return (
            "BRDC00IGS_R_"
            + str(date.year)
            + f"{dayOfYear:03d}"
            + "0000_01D_MN.rnx.gz"
        )

    @staticmethod
    def GetBroadcastNavigationUrl(
        date: datetime,
    ) -> str:
        return (
            "https://cddis.nasa.gov/archive/gnss/data/daily/"
            + str(date.year)
            + "/brdc/"
            + GnssVisibilityWorkflowMixin
            .GetBroadcastNavigationFileName(
                date
            )
        )

    @staticmethod
    def TryGetNavigationDateFromFileName(
        fileName: str,
    ) -> datetime | None:
        match = re.search(
            r"(?:^|_)(\d{4})(\d{3})\d{4}(?:_|\.|$)",
            fileName,
        )

        if match is None:
            return None

        try:
            year = int(match.group(1))
            doy = int(match.group(2))

            return (
                datetime(
                    year,
                    1,
                    1,
                )
                + timedelta(
                    days=doy - 1
                )
            )

        except Exception:
            return None

    def _poll_visibility_processing(
        self,
    ) -> None:
        shutdown = self._visibility_shutdown_future
        if shutdown is not None:
            if shutdown.done():
                canceled, show_finished_message = self._visibility_finish_request
                try:
                    shutdown.result()
                except Exception as ex:
                    # The UI must still be released if process-pool cleanup fails.
                    if not canceled:
                        QMessageBox.critical(self, "GNSS Visibility", "Unable to shut down worker processes: " + str(ex))
                        show_finished_message = False
                self._visibility_executor = None
                self._visibility_shutdown_future = None
                self._visibility_finish_request = None
                self._finish_visibility_processing(canceled, show_finished_message)
            return

        self._poll_background_state()

        future = self._visibility_future
        if self._cancel_event.is_set():
            if self._visibility_multicore_futures or future is None or future.done():
                self._finish_visibility_processing(canceled=True)
            return

        if future is None:
            return

        if not future.done():
            return

        self._visibility_future = None

        if self._visibility_phase == "navigation":
            try:
                navResult = future.result()

            except ProcessingCanceled:
                self._finish_visibility_processing(
                    canceled=True
                )
                return

            except Exception as ex:
                QMessageBox.critical(
                    self,
                    "Rinex Diagnosis",
                    (
                        "Unexpected navigation error: "
                        + str(ex)
                    ),
                )

                self._finish_visibility_processing(
                    canceled=False,
                    show_finished_message=False,
                )
                return

            if navResult.FailedDownloads:
                details = "\n".join(
                    (
                        result.FileName
                        + ": "
                        + result.ErrorMessage
                    )
                    for result in (
                        navResult.FailedDownloads[:5]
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

            self._visibility_phase = "files"
            self._visibility_current_index = 0
            self._start_next_visibility_file()
            return

        index = self._visibility_current_index

        try:
            results = future.result()

        except ProcessingCanceled:
            self._set_status_cell(
                index,
                "Canceled",
            )
            self._finish_visibility_processing(
                canceled=True
            )
            return

        except Exception as ex:
            self._set_status_cell(
                index,
                "Error",
            )

            QMessageBox.critical(
                self,
                "Rinex Diagnosis",
                "Unexpected error: " + str(ex),
            )

            self._finish_visibility_processing(
                canceled=False,
                show_finished_message=False,
            )
            return

        rinexFile = gVar.importedFilesPaths[
            index
        ]

        if results:
            try:
                self._write_visibility_outputs(Path(rinexFile), self._visibility_mode, results)
            except (OSError, ValueError) as ex:
                self._set_status_cell(index, "Error")
                QMessageBox.critical(self, "GNSS Visibility", "Unable to write output files: " + str(ex))
                self._finish_visibility_processing(canceled=False, show_finished_message=False)
                return

            self._set_status_cell(
                index,
                "Finished",
            )
            # Output files are written; a late worker report cannot lower this.
            self._visibility_shown_percent[index] = 100
            self._set_progress_cell(index, "100%")

        else:
            self._set_status_cell(
                index,
                "Error",
            )

        self._set_background_state(
            100,
            Path(rinexFile).name,
        )

        self._visibility_current_index += 1
        self._start_next_visibility_file()

    def button6_Click(self) -> None:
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

        FrequencyData.SetFrequencies(
            updatedFreqs
        )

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

            if (
                not trimmed
                or trimmed.startswith("#")
            ):
                updatedLines.append(line)
                continue

            entry = FrequencyUtils.ConfigEntry(trimmed)

            if entry is None:
                updatedLines.append(line)
                continue

            constellation = entry[0]

            if constellation in freqCopy:
                newLine = (
                    constellation
                    + ":"
                    + " ".join(
                        freqCopy[constellation]
                    )
                )

                updatedLines.append(newLine)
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

    def terminateProcess_Click(self) -> None:
        if not self._is_processing:
            return

        self._cancel_event.set()
        if self._visibility_process_cancel_event is not None:
            self._visibility_process_cancel_event.set()
        self.terminate_button.setEnabled(False)
        if self._visibility_multicore_futures:
            self._finish_visibility_processing(canceled=True)

    def _finish_visibility_processing(
        self,
        canceled: bool,
        show_finished_message: bool = True,
    ) -> None:
        if self._visibility_shutdown_future is not None:
            return
        if self._visibility_multicore_futures and self._visibility_executor is not None:
            # Stop active work as well as jobs already queued in the process pool.
            # On successful completion all futures are done, so this is harmless.
            if self._visibility_process_cancel_event is not None:
                self._visibility_process_cancel_event.set()
            for future in self._visibility_multicore_futures:
                future.cancel()
            if canceled:
                self._cancel_event.set()
                self.terminate_button.setEnabled(False)
                for row in range(self.file_table.rowCount()):
                    item = self.file_table.item(row, 2)
                    if item is not None and item.text() == "Working":
                        self._set_status_cell(row, "Stopping")
            self._visibility_finish_request = (canceled, show_finished_message)
            self._visibility_shutdown_future = Future()
            threading.Thread(
                target=_shutdown_visibility_pool,
                args=(
                    self._visibility_executor,
                    self._visibility_shutdown_future,
                    canceled,
                    tuple(self._visibility_multicore_futures),
                ),
                daemon=True,
            ).start()
            return

        self._visibility_timer.stop()
        readers = [self._visibility_future, *self._visibility_multicore_futures]

        if canceled:
            for row in range(
                self.file_table.rowCount()
            ):
                item = self.file_table.item(
                    row,
                    2,
                )

                if (
                    item is not None
                    and item.text() in ("Working", "Stopping")
                ):
                    self._set_status_cell(
                        row,
                        "Canceled",
                    )

        if self._visibility_executor is not None:
            self._visibility_executor.shutdown(
                wait=False,
                cancel_futures=True,
            )
            self._visibility_executor = None

        self._visibility_future = None
        self._visibility_multicore_futures = []
        self._visibility_process_cancel_event = None
        release_imported_observations(self, pending=readers)
        self.visibility_multicore_checkbox.setEnabled(True)
        self._is_processing = False
        self._visibility_phase = "idle"

        self.start_button.setText(
            "START\nPROCESS"
        )
        self.start_button.setEnabled(True)
        self.atx_button.setEnabled(True)
        self.visibility_plot_button.setEnabled(True)
        self.terminate_button.setEnabled(False)

        if (
            not canceled
            and show_finished_message
        ):
            QMessageBox.information(
                self,
                "Rinex Diagnosis",
                "Process Finished",
            )
