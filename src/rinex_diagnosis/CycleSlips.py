import math
from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable

from rinex_diagnosis.atxProcessor import atxProcessor
from rinex_diagnosis.BasicHandler import (
    ProcessingCanceled,
    get_special_event_record_count,
)
from rinex_diagnosis.calculateCutOff import calculateCutOff
from rinex_diagnosis.CycleSlipReport import (
    CycleSlipReport,
    LliRow,
    TurboEditRow,
)
from rinex_diagnosis.FrequencyUtils import FrequencyUtils
from rinex_diagnosis.gVar import gVar
from rinex_diagnosis.OrbFileMapper import OrbFileMapper
from rinex_diagnosis.ParseEpochLine import RinexUtils
from rinex_diagnosis.readHeader import readHeader
from rinex_diagnosis.rinex.observation_bounds import observation_bounds, phase_within_bounds
from rinex_diagnosis.RinexNavParser import RinexNavParser
from rinex_diagnosis.TurboEdit import (
    TurboEditDetector,
    TurboEditFrequency,
    TurboEditPoint,
)


@dataclass
class ProgressUpdate:
    FilePath: str
    Status: str


@dataclass(frozen=True)
class TurboEditConfig:
    Code1: str
    Code2: str
    Phase1: str
    Phase2: str
    # Optional fallback configurations are kept on the first configuration
    # so the historical single-configuration API remains compatible.
    Alternatives: tuple["TurboEditConfig", ...] = ()

    @property
    def PhasePair(self) -> str:
        return self.Phase1 + "/" + self.Phase2

    @property
    def ObservationTypes(self) -> tuple[str, str, str, str]:
        return (self.Code1, self.Code2, self.Phase1, self.Phase2)

    def AllConfigurations(self) -> tuple["TurboEditConfig", ...]:
        """Return configured pairs in the user's priority order."""
        return (self,) + self.Alternatives


@dataclass(frozen=True)
class CycleSlipFreeArc:
    """One PRIDE/TurboEdit ambiguity arc retained for Multipath.

    EpochIndices are zero-based positions in the normal-epoch sequence of the
    RINEX file. StartEpochNumber/EndEpochNumber are the corresponding one-based
    epoch numbers, which makes a slip at epoch 50 produce a new arc beginning
    at epoch 50. Missing/filtered epochs shorter than the PRIDE 600 s gap limit
    are simply absent from EpochIndices and do not create a new ambiguity arc.
    """

    Constellation: str
    SatId: str
    PhasePair: str
    EpochIndices: tuple[int, ...]
    StartEpochNumber: int
    EndEpochNumber: int
    StartEpoch: datetime
    EndEpoch: datetime


@dataclass(frozen=True)
class _EphemerisSearchIndex:
    """Prepared nearest-epoch lookup for one satellite.

    The source index is retained so an exact-distance tie selects the same
    navigation record as the original linear scan: whichever matching
    record appeared first in the broadcast file.
    """

    Epochs: tuple[datetime, ...]
    Candidates: tuple[object, ...]
    SourceIndices: tuple[int, ...]


class CycleSlips:
    @staticmethod
    def _throw_if_canceled(cancel_event) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise ProcessingCanceled()

    @staticmethod
    def _report_progress(
        progress: Callable[[ProgressUpdate], None] | None,
        filePath: str,
        status: str,
    ) -> None:
        if progress is not None:
            progress(
                ProgressUpdate(
                    FilePath=filePath,
                    Status=status,
                )
            )

    @staticmethod
    def _percent_reporter(percent, total, first, last):
        """Map positions 0..total onto first..last percent; report rising values only."""
        if percent is None:
            return None
        total = max(total, 1)
        reported = first - 1

        def report(position):
            nonlocal reported
            value = first + min(position, total) * (last - first) // total
            if value > reported:
                reported = value
                percent(value)

        return report

    @staticmethod
    def _active_date_ranges(dateRanges=None):
        return gVar.dateRanges if dateRanges is None else dateRanges

    @staticmethod
    def _normalize_satellite_id(satId: str) -> str | None:
        """Normalize RINEX satellite IDs, e.g. ``C 9`` -> ``C09``."""
        if satId is None:
            return None

        raw = satId.strip()

        if len(raw) < 2:
            return None

        system = raw[0]
        numberPart = raw[1:].strip()

        if not numberPart.isdigit():
            return None

        return f"{system}{int(numberPart):02d}"

    @staticmethod
    def _valid_satellite_line(line: str) -> bool:
        if not line.strip() or len(line) < 3:
            return False

        payload = line[3:] if len(line) > 3 else ""

        return not any(
            character.isalpha()
            for character in payload
        )

    @staticmethod
    def _find_closest_ephemeris(
        candidates,
        targetEpoch: datetime,
    ):
        closest = None
        closestSeconds = None

        for candidate in candidates:
            differenceSeconds = abs(
                (candidate.Epoch - targetEpoch).total_seconds()
            )

            if (
                closestSeconds is None
                or differenceSeconds < closestSeconds
            ):
                closest = candidate
                closestSeconds = differenceSeconds

        return closest

    @staticmethod
    def _build_ephemeris_search_indices(
        ephemeridesByPRN: dict[str, list],
    ) -> dict[str, _EphemerisSearchIndex]:
        """Build one binary-search table per PRN.

        A daily multi-GNSS broadcast file can contain hundreds of records
        for one PRN. Searching every record at every observation epoch is
        unnecessarily expensive. This preparation is purely an indexing
        optimization; it does not change which ephemeris is selected.
        """
        prepared: dict[str, _EphemerisSearchIndex] = {}

        for prn, candidates in ephemeridesByPRN.items():
            # Keep only the first source record for an identical epoch. The
            # original linear scan also wins ties by source-file order.
            firstByEpoch: dict[datetime, tuple[int, object]] = {}
            for sourceIndex, candidate in enumerate(candidates):
                if candidate.Epoch not in firstByEpoch:
                    firstByEpoch[candidate.Epoch] = (
                        sourceIndex,
                        candidate,
                    )

            ordered = sorted(
                (epoch, sourceIndex, candidate)
                for epoch, (sourceIndex, candidate)
                in firstByEpoch.items()
            )

            if not ordered:
                continue

            prepared[prn] = _EphemerisSearchIndex(
                Epochs=tuple(item[0] for item in ordered),
                SourceIndices=tuple(item[1] for item in ordered),
                Candidates=tuple(item[2] for item in ordered),
            )

        return prepared

    @staticmethod
    def _find_closest_ephemeris_indexed(
        searchIndex: _EphemerisSearchIndex | None,
        targetEpoch: datetime,
    ):
        """Return the same nearest record as the original linear scan."""
        if searchIndex is None or not searchIndex.Epochs:
            return None

        insertion = bisect_left(
            searchIndex.Epochs,
            targetEpoch,
        )

        candidatePositions: list[int] = []
        if insertion < len(searchIndex.Epochs):
            candidatePositions.append(insertion)
        if insertion > 0:
            candidatePositions.append(insertion - 1)

        bestPosition = min(
            candidatePositions,
            key=lambda position: (
                abs(
                    (
                        searchIndex.Epochs[position]
                        - targetEpoch
                    ).total_seconds()
                ),
                searchIndex.SourceIndices[position],
            ),
        )

        return searchIndex.Candidates[bestPosition]

    @staticmethod
    def _extract_turboedit_observations(
        dataLine: str,
        requiredIndices: tuple[tuple[str, int], ...],
    ) -> dict[str, float] | None:
        """Read only the four configured code/phase values.

        TurboEdit needs two code and two carrier-phase observations. Parsing
        every observation field in a long RINEX satellite record creates a
        large amount of unnecessary Python work. This helper reads the same
        fixed-width 14-character numeric field used by ParseDataLine, while
        keeping the existing comma-decimal compatibility.
        """
        values: dict[str, float] = {}

        for obsType, observationIndex in requiredIndices:
            fieldStart = 3 + observationIndex * 16
            valueText = dataLine[fieldStart : fieldStart + 14].strip()

            if not valueText:
                return None

            try:
                value = float(valueText.replace(",", "."))
            except ValueError:
                return None

            if not math.isfinite(value) or value == 0.0:
                return None

            values[obsType] = value

        return values

    @staticmethod
    def _resolve_constellation_group_and_block(
        satId: str,
        epoch: datetime,
        dateRanges=None,
    ) -> tuple[str, str | None]:
        if satId is None or not satId.strip():
            return "UNK", None

        system = satId[0]

        if system == "G":
            return "G", None
        if system == "R":
            return "R", None
        if system == "E":
            return "E", None
        if system == "J":
            return "J", None
        if system == "I":
            return "I", None
        if system == "Q":
            return "Q", None
        if system == "S":
            return "S", None

        if system == "C":
            activeDateRanges = CycleSlips._active_date_ranges(
                dateRanges
            )

            beidouBlock = None

            if activeDateRanges is not None:
                beidouBlock = atxProcessor.GetCorrespondingBlock(
                    activeDateRanges,
                    epoch,
                    satId,
                )

            if beidouBlock:
                upperBlock = beidouBlock.upper()

                if "BEIDOU-2" in upperBlock:
                    return "C2", beidouBlock

                if "BEIDOU-3" in upperBlock:
                    return "C3", beidouBlock

            return "C", beidouBlock

        return "UNK", None

    @staticmethod
    def ResolveConstellationGroup(
        satId: str,
        epoch: datetime,
        dateRanges=None,
    ) -> str:
        constellation, _ = (
            CycleSlips._resolve_constellation_group_and_block(
                satId,
                epoch,
                dateRanges,
            )
        )
        return constellation

    @staticmethod
    def _read_file_and_header(
        filePath: str,
        cancel_event,
    ) -> tuple[
        list[str],
        int,
        dict[str, list[str]],
        tuple[float, float, float],
    ]:
        CycleSlips._throw_if_canceled(cancel_event)

        with open(
            filePath,
            "r",
            encoding="utf-8-sig",
        ) as reader:
            rinexFileContent = reader.read().splitlines()

        obsTypesHeaderLines: list[str] = []
        endHeaderIndex = 0
        receiverX = 0.0
        receiverY = 0.0
        receiverZ = 0.0

        for index, line in enumerate(rinexFileContent):
            CycleSlips._throw_if_canceled(cancel_event)

            if "SYS / # / OBS TYPES" in line:
                obsTypesHeaderLines.append(line)

            if "APPROX POSITION XYZ" in line:
                parts = line.strip().split()

                if len(parts) >= 4:
                    receiverX = float(parts[0])
                    receiverY = float(parts[1])
                    receiverZ = float(parts[2])

            if "END OF HEADER" in line:
                endHeaderIndex = index + 1
                break

        headerOBStypes = readHeader.getObservationTypes(
            obsTypesHeaderLines
        )
        headerOBStypes.pop("S", None)

        return (
            rinexFileContent,
            endHeaderIndex,
            headerOBStypes,
            (receiverX, receiverY, receiverZ),
        )

    @staticmethod
    def _first_normal_epoch(
        rinexFileContent: list[str],
        startIndex: int,
        cancel_event,
    ):
        index = startIndex

        while index < len(rinexFileContent):
            CycleSlips._throw_if_canceled(cancel_event)
            line = rinexFileContent[index]

            if not line.startswith(">"):
                index += 1
                continue

            specialRecordCount = get_special_event_record_count(line)

            if specialRecordCount is not None:
                index += specialRecordCount + 1
                continue

            epochInfo = RinexUtils.ParseVisibilityEpoch(line)

            if epochInfo is not None:
                return epochInfo

            index += 1

        return None

    @staticmethod
    def _load_navigation_for_cutoff(
        filePath: str,
        rinexFileContent: list[str],
        startIndex: int,
        cancel_event,
    ) -> tuple[dict[str, list], dict[str, list]]:
        firstEpoch = CycleSlips._first_normal_epoch(
            rinexFileContent,
            startIndex,
            cancel_event,
        )

        if firstEpoch is None:
            raise RuntimeError(
                "No epoch lines found in observation file."
            )

        orbitFolder = Path(filePath).parent / "navdata"
        mapper = OrbFileMapper(str(orbitFolder))
        navDataFilePath = mapper.GetFileForDate(
            firstEpoch.EpochDate
        )

        if (
            not navDataFilePath
            or not Path(navDataFilePath).is_file()
        ):
            raise FileNotFoundError(
                "Navigation data file not found for "
                + firstEpoch.EpochDate.strftime("%Y-%m-%d")
                + "."
            )

        CycleSlips._throw_if_canceled(cancel_event)
        ephemerides = RinexNavParser.LoadEphemerides(
            navDataFilePath
        )
        CycleSlips._throw_if_canceled(cancel_event)
        glonassEphemerides = (
            RinexNavParser.LoadGlonassEphemerides(
                navDataFilePath
            )
        )

        # Same Python performance adaptation used by the optimized cutoff
        # handlers: group the navigation records by PRN once, while
        # preserving the source ephemeris order inside each group.
        ephemeridesByPRN: dict[str, list] = {}
        for eph in ephemerides:
            ephemeridesByPRN.setdefault(eph.PRN, []).append(eph)

        glonassEphemeridesByPRN: dict[str, list] = {}
        for eph in glonassEphemerides:
            glonassEphemeridesByPRN.setdefault(
                eph.PRN,
                [],
            ).append(eph)

        return ephemeridesByPRN, glonassEphemeridesByPRN

    @staticmethod
    def _satellite_elevation(
        satId: str,
        epoch: datetime,
        receiverPosition: tuple[float, float, float],
        ephemeridesByPRN: dict[str, list],
        glonassEphemeridesByPRN: dict[str, list],
        beidouBlock: str | None,
        ephemerisSearchByPRN: dict[
            str, _EphemerisSearchIndex
        ] | None = None,
        glonassSearchByPRN: dict[
            str, _EphemerisSearchIndex
        ] | None = None,
    ) -> float | None:
        satX = 0.0
        satY = 0.0
        satZ = 0.0

        if satId.startswith("C"):
            if (
                RinexNavParser.GetBeiDouOrbitTypeFromBlock(
                    beidouBlock
                )
                is None
            ):
                return None

        if satId.startswith("R"):
            if glonassSearchByPRN is not None:
                eph = CycleSlips._find_closest_ephemeris_indexed(
                    glonassSearchByPRN.get(satId),
                    epoch,
                )
            else:
                eph = CycleSlips._find_closest_ephemeris(
                    glonassEphemeridesByPRN.get(satId, ()),
                    epoch,
                )

            if eph is None:
                return None

            satX, satY, satZ = RinexNavParser.ComputeRECEF(
                eph,
                epoch,
            )

        else:
            if ephemerisSearchByPRN is not None:
                eph = CycleSlips._find_closest_ephemeris_indexed(
                    ephemerisSearchByPRN.get(satId),
                    epoch,
                )
            else:
                eph = CycleSlips._find_closest_ephemeris(
                    ephemeridesByPRN.get(satId, ()),
                    epoch,
                )

            if eph is None:
                return None

            if satId.startswith("C"):
                satX, satY, satZ = RinexNavParser.ComputeECEF(
                    eph,
                    epoch,
                    beidouBlock,
                )
            else:
                satX, satY, satZ = RinexNavParser.ComputeECEF(
                    eph,
                    epoch,
                )

        receiverX, receiverY, receiverZ = receiverPosition

        return calculateCutOff.calculate(
            satX * 1000,
            satY * 1000,
            satZ * 1000,
            receiverX,
            receiverY,
            receiverZ,
            epoch,
            satId,
        )

    @staticmethod
    async def LLI_Process(
        filePaths: Iterable[str],
        progress: Callable[[ProgressUpdate], None] | None,
        cancel_event,
        userOBStypes: dict[str, list[str]],
        userSelectedSystems: list[str],
        cutoff_input: int | None,
        dateRanges=None,
        antex_prns: frozenset[str] | None = None,
        *,
        percent: Callable[[str, int], None] | None = None,
    ) -> None:
        """``percent(filePath, value)`` optionally receives rising percentages."""
        files = list(filePaths)

        if not files:
            return

        firstOutputDir = Path(files[0]).parent / "CycleSlip_Output"
        errorLog: list[str] = []

        for filePath in files:
            CycleSlips._throw_if_canceled(cancel_event)
            CycleSlips._report_progress(
                progress,
                filePath,
                "Working",
            )

            try:
                CycleSlips.RunLLI_OnFile(
                    filePath,
                    cancel_event,
                    userOBStypes,
                    userSelectedSystems,
                    cutoff_input,
                    dateRanges,
                    antex_prns=antex_prns,
                    progress=(
                        None if percent is None
                        else lambda value, path=filePath: percent(path, value)
                    ),
                )

                CycleSlips._report_progress(
                    progress,
                    filePath,
                    "Finished",
                )

            except ProcessingCanceled:
                CycleSlips._report_progress(
                    progress,
                    filePath,
                    "Canceled",
                )
                raise

            except Exception:
                # Preserve the original C# LLI ProcessCore behavior: a
                # per-file exception sets Error and processing continues.
                # The original C# LLI branch does not populate ErrorLog.txt.
                CycleSlips._report_progress(
                    progress,
                    filePath,
                    "Error",
                )

        firstOutputDir.mkdir(parents=True, exist_ok=True)
        errorLogPath = firstOutputDir / "ErrorLog.txt"
        errorLogPath.write_text(
            "\n".join(errorLog)
            + ("\n" if errorLog else ""),
            encoding="utf-8",
        )

    @staticmethod
    def RunLLI_OnFile(
        filePath: str,
        cancel_event,
        userOBStypes: dict[str, list[str]],
        userSelectedSystems: list[str],
        cutoff_input: int | None = None,
        dateRanges=None,
        antex_prns: frozenset[str] | None = None,
        *,
        progress: Callable[[int], None] | None = None,
    ) -> None:
        """``progress`` optionally receives rising percentages: 0-98 while the
        epochs are scanned and 99 once the report is written."""
        lliByConstellation: dict[str, list[LliRow]] = {}
        availablePhaseCounts: dict[str, dict[str, int]] = {}

        inputPath = Path(filePath)
        outputDir = inputPath.parent / "CycleSlip_Output"
        outputDir.mkdir(parents=True, exist_ok=True)

        outputFileName = inputPath.with_suffix(".lli.txt").name
        outputPath = outputDir / outputFileName

        # The C# method creates/truncates this output before scanning.
        outputPath.write_text("", encoding="utf-8-sig")

        (
            rinexFileContent,
            startIndex,
            headerOBStypes,
            receiverPosition,
        ) = CycleSlips._read_file_and_header(
            filePath,
            cancel_event,
        )

        userOBStypes = FrequencyUtils.ResolveForHeader(
            userOBStypes, headerOBStypes, userSelectedSystems, require_available=True,
        )

        if not headerOBStypes:
            return

        # Elevation is part of every detailed LLI output record, even
        # when the user leaves the cutoff field blank. Therefore the
        # broadcast navigation data are always loaded. A cutoff value,
        # when supplied, only controls filtering; it no longer controls
        # whether elevation is computed.
        (
            ephemeridesByPRN,
            glonassEphemeridesByPRN,
        ) = CycleSlips._load_navigation_for_cutoff(
            filePath,
            rinexFileContent,
            startIndex,
            cancel_event,
        )

        index = startIndex
        scanPercent = CycleSlips._percent_reporter(
            progress, len(rinexFileContent) - startIndex, 0, 98,
        )

        while index < len(rinexFileContent):
            CycleSlips._throw_if_canceled(cancel_event)
            line = rinexFileContent[index]

            if not line.startswith(">"):
                index += 1
                continue

            if scanPercent is not None:
                scanPercent(index - startIndex)

            specialRecordCount = get_special_event_record_count(line)

            if specialRecordCount is not None:
                index += specialRecordCount + 1
                continue

            epochInfo = RinexUtils.ParseVisibilityEpoch(line)

            if epochInfo is None:
                index += 1
                continue

            currentEpoch = epochInfo.EpochDate
            satelliteCount = epochInfo.SatelliteCount

            firstSatelliteIndex = index + 1
            afterEpochIndex = firstSatelliteIndex + satelliteCount

            for satelliteIndex in range(
                firstSatelliteIndex,
                min(afterEpochIndex, len(rinexFileContent)),
            ):
                CycleSlips._throw_if_canceled(cancel_event)
                dataLine = rinexFileContent[satelliteIndex]

                if not CycleSlips._valid_satellite_line(dataLine):
                    continue

                satId = CycleSlips._normalize_satellite_id(dataLine[:3])
                if satId is None:
                    continue
                if antex_prns is not None and satId not in antex_prns:
                    continue

                # Preserve the original RINEX file while accepting receiver
                # observations that incorrectly use comma decimals.
                parsed = RinexUtils.ParseDataLine(
                    dataLine.replace(",", ".")
                )

                if parsed is None:
                    continue

                _, observations = parsed

                conId, beidouBlock = (
                    CycleSlips._resolve_constellation_group_and_block(
                        satId,
                        currentEpoch,
                        dateRanges,
                    )
                )

                if conId == "S":
                    continue

                if (
                    conId not in userOBStypes
                    or conId not in headerOBStypes
                    or conId not in userSelectedSystems
                ):
                    continue

                # Always calculate elevation so every flagged LLI
                # record can report it. If a cutoff is supplied, use the
                # same calculated elevation for filtering.
                elevation = CycleSlips._satellite_elevation(
                    satId,
                    currentEpoch,
                    receiverPosition,
                    ephemeridesByPRN,
                    glonassEphemeridesByPRN,
                    beidouBlock,
                )

                if cutoff_input is not None:
                    if elevation is None or elevation < cutoff_input:
                        continue

                headerList = headerOBStypes[conId]
                bounds = observation_bounds(satId.encode("ascii"), beidouBlock)

                for obsType in userOBStypes[conId]:
                    # RINEX LLI is defined only for carrier-phase
                    # observations. Ignore code/Doppler/SNR entries even
                    # if a malformed file places a digit in that slot.
                    if not obsType.startswith("L"):
                        continue

                    headerCode = conId + "_" + obsType

                    try:
                        observationIndex = headerList.index(
                            headerCode
                        )
                    except ValueError:
                        continue

                    if observationIndex >= len(observations):
                        continue

                    obsValue = observations[observationIndex][0]
                    lli = observations[observationIndex][1]
                    if bounds is not None and (
                        not math.isfinite(obsValue) or obsValue == 0
                        or not phase_within_bounds(obsValue, bounds[1])
                    ):
                        continue

                    if (
                        math.isfinite(obsValue)
                        and obsValue != 0.0
                    ):
                        constellationCounts = (
                            availablePhaseCounts.setdefault(
                                conId,
                                {},
                            )
                        )
                        constellationCounts[obsType] = (
                            constellationCounts.get(obsType, 0) + 1
                        )

                    if lli >= 0 and (lli & 1) != 0:
                        lliByConstellation.setdefault(
                            conId,
                            [],
                        ).append(
                            LliRow(
                                Epoch=currentEpoch,
                                SatId=satId,
                                Lli=lli,
                                ObsType=obsType,
                                Elevation=elevation,
                            )
                        )

            index = afterEpochIndex

        report = CycleSlipReport.Build(
            filePath,
            lliByConstellation,
            userOBStypes,
            cutoff_input,
            availablePhaseCounts,
        )

        outputPath.write_text(
            report,
            encoding="utf-8-sig",
        )
        if progress is not None:
            progress(99)

    @staticmethod
    def ValidateTurboEditConfiguration(
        userOBStypes: dict[str, list[str]],
        userSelectedSystems: list[str],
    ) -> tuple[dict[str, TurboEditConfig], list[str]]:
        """Validate one or more prioritized dual-frequency configurations.

        The existing single-entry format remains valid, for example::

            E:C1C C5Q L1C L5Q

        Additional alternatives may be appended in the same constellation
        field by separating four-observation groups with "or" (or legacy semicolons)::

            E:C1C C5Q L1C L5Q or C1X C5X L1X L5X

        Alternatives are retained in the written order.  For each RINEX file
        the first alternative whose four observations are present in that
        file's header is selected for the complete file.
        """
        configs: dict[str, TurboEditConfig] = {}
        errors: list[str] = []

        for conId in userSelectedSystems:
            alternativeTexts = [
                " ".join(group)
                for group in FrequencyUtils.ObservationGroups(userOBStypes.get(conId, []))
            ]

            if not alternativeTexts:
                errors.append(
                    f"{conId}: at least one four-observation TurboEdit "
                    "configuration is required."
                )
                continue

            alternatives: list[TurboEditConfig] = []
            constellationHasError = False

            for alternativeIndex, alternativeText in enumerate(
                alternativeTexts,
                start=1,
            ):
                values = alternativeText.split()
                label = (
                    f"{conId} alternative {alternativeIndex}"
                    if len(alternativeTexts) > 1
                    else conId
                )

                if len(values) != 4:
                    errors.append(
                        f"{label}: exactly four observations are required "
                        "(two code + two phase)."
                    )
                    constellationHasError = True
                    continue

                if any(len(value) != 3 for value in values):
                    errors.append(
                        f"{label}: every observation type must contain "
                        "exactly three characters."
                    )
                    constellationHasError = True
                    continue

                codeTypes = [
                    value for value in values if value.startswith("C")
                ]
                phaseTypes = [
                    value for value in values if value.startswith("L")
                ]

                if len(codeTypes) != 2 or len(phaseTypes) != 2:
                    errors.append(
                        f"{label}: configuration must contain two Cxx code "
                        "and two Lxx carrier-phase observations."
                    )
                    constellationHasError = True
                    continue

                pairs: list[tuple[str, str]] = []
                pairError = False
                for codeType in codeTypes:
                    matchingPhase = next(
                        (
                            phaseType
                            for phaseType in phaseTypes
                            if phaseType[1:] == codeType[1:]
                        ),
                        None,
                    )
                    if matchingPhase is None:
                        errors.append(
                            f"{label}: {codeType} has no corresponding "
                            f"L{codeType[1:]} phase observation."
                        )
                        pairError = True
                        break
                    pairs.append((codeType, matchingPhase))

                if pairError:
                    constellationHasError = True
                    continue

                if pairs[0][0][1] == pairs[1][0][1]:
                    errors.append(
                        f"{label}: two different frequency bands are required."
                    )
                    constellationHasError = True
                    continue

                # Reject observation codes that are not defined for this
                # constellation in the supported RINEX 3.05 signal tables.
                unsupported = [
                    obsType
                    for pair in pairs
                    for obsType in pair
                    if not TurboEditFrequency.is_supported_observation(
                        conId,
                        obsType,
                    )
                ]
                if unsupported:
                    errors.append(
                        f"{label}: unsupported RINEX 3.05 observation "
                        "type(s): " + ", ".join(unsupported) + "."
                    )
                    constellationHasError = True
                    continue

                alternatives.append(
                    TurboEditConfig(
                        Code1=pairs[0][0],
                        Code2=pairs[1][0],
                        Phase1=pairs[0][1],
                        Phase2=pairs[1][1],
                    )
                )

            if constellationHasError or not alternatives:
                continue

            first = alternatives[0]
            configs[conId] = TurboEditConfig(
                Code1=first.Code1,
                Code2=first.Code2,
                Phase1=first.Phase1,
                Phase2=first.Phase2,
                Alternatives=tuple(alternatives[1:]),
            )

        return configs, errors

    @staticmethod
    def _read_header_observation_types_only(
        filePath: str,
    ) -> dict[str, list[str]]:
        obsTypesHeaderLines: list[str] = []

        with open(filePath, "r", encoding="utf-8-sig") as reader:
            for rawLine in reader:
                line = rawLine.rstrip("\r\n")
                if "SYS / # / OBS TYPES" in line:
                    obsTypesHeaderLines.append(line)
                if "END OF HEADER" in line:
                    break

        if not obsTypesHeaderLines:
            return {}

        header = readHeader.getObservationTypes(obsTypesHeaderLines)
        header.pop("S", None)
        return header

    @staticmethod
    def _select_turboedit_config_for_header(
        conId: str,
        configured: TurboEditConfig,
        headerList: list[str] | None,
    ) -> TurboEditConfig | None:
        """Choose the first configured pair available in one RINEX header."""
        available = set(headerList or ())

        for candidate in configured.AllConfigurations():
            if all(
                conId + "_" + obsType in available
                for obsType in candidate.ObservationTypes
            ):
                return candidate

        return None

    @staticmethod
    def GetMissingTurboEditObservations(
        filePath: str,
        configs: dict[str, TurboEditConfig],
        userSelectedSystems: list[str],
    ) -> dict[str, list[str]]:
        """Report missing observations only when no alternative can be used."""
        header = CycleSlips._read_header_observation_types_only(filePath)
        missing: dict[str, list[str]] = {}

        for conId in userSelectedSystems:
            configured = configs.get(conId)
            if configured is None:
                continue

            headerList = header.get(conId)
            selected = CycleSlips._select_turboedit_config_for_header(
                conId,
                configured,
                headerList,
            )
            if selected is not None:
                continue

            available = set(headerList or ())
            candidates = configured.AllConfigurations()

            # Preserve the historical single-pair warning content exactly.
            if len(candidates) == 1:
                absent = [
                    obsType
                    for obsType in candidates[0].ObservationTypes
                    if conId + "_" + obsType not in available
                ]
                if absent:
                    missing[conId] = absent
                continue

            # With fallbacks, show why every configured alternative failed.
            details: list[str] = []
            for pairIndex, candidate in enumerate(candidates, start=1):
                absent = [
                    obsType
                    for obsType in candidate.ObservationTypes
                    if conId + "_" + obsType not in available
                ]
                pairText = " ".join(candidate.ObservationTypes)
                details.append(
                    f"pair {pairIndex} [{pairText}] missing: "
                    + ", ".join(absent)
                )

            missing[conId] = details

        return missing

    @staticmethod
    def _epoch_seconds(epoch: datetime) -> float:
        midnight = epoch.replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        )
        return epoch.toordinal() * 86400.0 + (
            epoch - midnight
        ).total_seconds()

    @staticmethod
    def _glonass_channel(
        satId: str,
        glonassEphemeridesByPRN: dict[str, list],
    ) -> int | None:
        """Return the daily FDMA channel from the first broadcast record.

        GLONASS legacy G1/G2 carrier frequencies depend on the satellite
        channel number. The channel is constant for the daily broadcast file,
        so use the first record for the requested PRN instead of tying the
        frequency lookup to the closest ephemeris epoch.
        """
        records = glonassEphemeridesByPRN.get(satId, ())
        if not records:
            return None

        channel = records[0].FrequencyNumber
        if channel is None:
            return None

        channel = int(channel)
        if channel < -7 or channel > 13:
            return None

        return channel

    @staticmethod
    def _median_epoch_interval(epochs: list[datetime]) -> float:
        differences = sorted(
            (epochs[index] - epochs[index - 1]).total_seconds()
            for index in range(1, len(epochs))
            if epochs[index] > epochs[index - 1]
        )
        if not differences:
            return 0.0
        middle = len(differences) // 2
        if len(differences) % 2:
            return differences[middle]
        return (differences[middle - 1] + differences[middle]) / 2.0

    @staticmethod
    async def TurboEdit_Process(
        filePaths: Iterable[str],
        progress: Callable[[ProgressUpdate], None] | None,
        cancel_event,
        userOBStypes: dict[str, list[str]],
        userSelectedSystems: list[str],
        cutoff_input: int | None,
        dateRanges=None,
        threshold_profile: str = "strict",
        antex_prns: frozenset[str] | None = None,
        *,
        percent: Callable[[str, int], None] | None = None,
    ) -> None:
        """``percent(filePath, value)`` optionally receives rising percentages."""
        files = list(filePaths)
        if not files:
            return

        configs, errors = CycleSlips.ValidateTurboEditConfiguration(
            userOBStypes,
            userSelectedSystems,
        )
        if errors:
            raise ValueError(" ".join(errors))

        firstOutputDir = Path(files[0]).parent / "CycleSlip_Output"

        for filePath in files:
            CycleSlips._throw_if_canceled(cancel_event)
            CycleSlips._report_progress(progress, filePath, "Working")

            try:
                CycleSlips.RunTurboEdit_OnFile(
                    filePath,
                    cancel_event,
                    configs,
                    userSelectedSystems,
                    cutoff_input,
                    dateRanges,
                    threshold_profile=threshold_profile,
                    antex_prns=antex_prns,
                    progress=(
                        None if percent is None
                        else lambda value, path=filePath: percent(path, value)
                    ),
                )
                CycleSlips._report_progress(
                    progress,
                    filePath,
                    "Finished",
                )
            except ProcessingCanceled:
                CycleSlips._report_progress(
                    progress,
                    filePath,
                    "Canceled",
                )
                raise
            except Exception:
                CycleSlips._report_progress(
                    progress,
                    filePath,
                    "Error",
                )

        firstOutputDir.mkdir(parents=True, exist_ok=True)
        errorLogPath = firstOutputDir / "ErrorLog.txt"
        if not errorLogPath.exists():
            errorLogPath.write_text("", encoding="utf-8")

    @staticmethod
    def _build_cycle_slip_free_arcs(
        conId: str,
        satId: str,
        phasePair: str,
        points: list[TurboEditPoint | None],
        flaggedIndices: set[int],
    ) -> list[CycleSlipFreeArc]:
        """Build ambiguity arcs using the detector's slip/gap convention.

        A detected slip belongs to the first epoch of the new arc. Long
        reacquisition gaps use the same 600 s boundary as TurboEditDetector.
        """
        usableIndices = [
            index for index, point in enumerate(points) if point is not None
        ]
        if not usableIndices:
            return []

        arcs: list[CycleSlipFreeArc] = []
        currentIndices: list[int] = []
        previousIndex: int | None = None

        def append_current_arc() -> None:
            if not currentIndices:
                return

            firstIndex = currentIndices[0]
            lastIndex = currentIndices[-1]
            firstPoint = points[firstIndex]
            lastPoint = points[lastIndex]
            assert firstPoint is not None
            assert lastPoint is not None

            arcs.append(
                CycleSlipFreeArc(
                    Constellation=conId,
                    SatId=satId,
                    PhasePair=phasePair,
                    EpochIndices=tuple(currentIndices),
                    StartEpochNumber=firstIndex + 1,
                    EndEpochNumber=lastIndex + 1,
                    StartEpoch=firstPoint.Epoch,
                    EndEpoch=lastPoint.Epoch,
                )
            )

        for currentIndex in usableIndices:
            point = points[currentIndex]
            assert point is not None

            startsNewArc = False
            if previousIndex is not None:
                previousPoint = points[previousIndex]
                assert previousPoint is not None
                startsNewArc = (
                    currentIndex in flaggedIndices
                    or point.Seconds - previousPoint.Seconds
                    > TurboEditDetector.GAP_SECONDS
                )

            if startsNewArc:
                append_current_arc()
                currentIndices = []

            currentIndices.append(currentIndex)
            previousIndex = currentIndex

        append_current_arc()
        return arcs

    @staticmethod
    def RunTurboEdit_OnFile(
        filePath: str,
        cancel_event,
        configs: dict[str, TurboEditConfig],
        userSelectedSystems: list[str],
        cutoff_input: int | None = None,
        dateRanges=None,
        *,
        write_output: bool = True,
        collect_cycle_slip_free_arcs: bool = False,
        apply_observation_bounds: bool = True,
        threshold_profile: str = "strict",
        antex_prns: frozenset[str] | None = None,
        progress: Callable[[int], None] | None = None,
    ) -> dict[tuple[str, str], list[CycleSlipFreeArc]] | None:
        """Run the existing PRIDE/TurboEdit detector on one RINEX file.

        Cycle Slip keeps the historical default (``write_output=True``).
        Multipath uses ``write_output=False`` together with
        ``collect_cycle_slip_free_arcs=True`` so exactly the same detector is
        reused without creating ``CycleSlip_Output`` files.

        ``progress`` optionally receives rising percentages: 0-50 while the
        epochs are scanned, 50-98 while satellites are checked (weighted by
        their number of points) and 99 at the end.  On daily 30 s files the
        detection stage measured roughly 30-65% of the run time.
        """
        inputPath = Path(filePath)
        outputPath: Path | None = None

        if write_output:
            outputDir = inputPath.parent / "CycleSlip_Output"
            outputDir.mkdir(parents=True, exist_ok=True)

            outputFileName = inputPath.with_suffix(".turboedit.txt").name
            outputPath = outputDir / outputFileName
            outputPath.write_text("", encoding="utf-8-sig")

        (
            rinexFileContent,
            startIndex,
            headerOBStypes,
            receiverPosition,
        ) = CycleSlips._read_file_and_header(
            filePath,
            cancel_event,
        )

        if not headerOBStypes:
            return {} if collect_cycle_slip_free_arcs else None

        # BeiDou generation/orbit classification is queried for every usable
        # BeiDou record.  Index the ANTEX ranges once by PRN so each lookup
        # scans only that PRN's small date-range list instead of the complete
        # ANTEX table.  Per-PRN source order is preserved by BuildRangeIndex,
        # so block selection is identical to the original linear scan.
        activeDateRanges = CycleSlips._active_date_ranges(dateRanges)
        turboEditDateRangeIndex = (
            None
            if activeDateRanges is None
            else atxProcessor.BuildRangeIndex(activeDateRanges)
        )

        (
            ephemeridesByPRN,
            glonassEphemeridesByPRN,
        ) = CycleSlips._load_navigation_for_cutoff(
            filePath,
            rinexFileContent,
            startIndex,
            cancel_event,
        )

        # Prepare nearest-ephemeris binary-search tables once. Multi-GNSS
        # daily broadcast files can contain many records for one PRN; the
        # original repeated linear scan was a major execution bottleneck.
        ephemerisSearchByPRN = (
            CycleSlips._build_ephemeris_search_indices(
                ephemeridesByPRN
            )
        )
        glonassSearchByPRN = (
            CycleSlips._build_ephemeris_search_indices(
                glonassEphemeridesByPRN
            )
        )

        # Resolve the four configured observation-column indices once per
        # constellation. The old loop searched headerList.index(...) four
        # times for every satellite at every epoch even though the header is
        # constant for the complete RINEX file.
        configuredObservationIndices: dict[
            str, tuple[TurboEditConfig, tuple[tuple[str, int], ...]]
        ] = {}
        for conId in userSelectedSystems:
            configured = configs.get(conId)
            headerList = headerOBStypes.get(conId)
            if configured is None or headerList is None:
                continue

            # Select once per RINEX file, in the exact order entered by the
            # user.  If pair 1 is present in the header it is used throughout
            # the file; pair 2/3/... is considered only when all four fields
            # of every earlier pair are absent/incomplete at header level.
            config = CycleSlips._select_turboedit_config_for_header(
                conId,
                configured,
                headerList,
            )
            if config is None:
                continue

            prepared: list[tuple[str, int]] = []
            for obsType in config.ObservationTypes:
                # Selection above guarantees these lookups.  Keep the guarded
                # lookup to remain defensive against malformed headers.
                try:
                    observationIndex = headerList.index(
                        conId + "_" + obsType
                    )
                except ValueError:
                    prepared = []
                    break
                prepared.append((obsType, observationIndex))

            if len(prepared) == 4:
                configuredObservationIndices[conId] = (
                    config,
                    tuple(prepared),
                )

        # Carrier frequencies are also constant for every non-GLONASS
        # constellation and for GLONASS CDMA-only pairs. Legacy GLONASS
        # FDMA pairs are constant per PRN within the daily broadcast file,
        # so cache those after the first lookup for each satellite.
        staticFrequencyPairs: dict[str, tuple[float, float] | None] = {}
        glonassRequiresFdma = False
        glonassIsCdma = False
        for conId, (config, _) in configuredObservationIndices.items():
            if conId == "R":
                glonassRequiresFdma = (
                    TurboEditFrequency.requires_glonass_fdma_channel(
                        config.Phase1
                    )
                    or TurboEditFrequency.requires_glonass_fdma_channel(
                        config.Phase2
                    )
                )
                glonassIsCdma = (
                    TurboEditFrequency.is_glonass_cdma_observation(
                        config.Phase1
                    )
                    or TurboEditFrequency.is_glonass_cdma_observation(
                        config.Phase2
                    )
                )
                if not glonassRequiresFdma:
                    frequency1 = TurboEditFrequency.frequency_hz(
                        conId, config.Phase1, None
                    )
                    frequency2 = TurboEditFrequency.frequency_hz(
                        conId, config.Phase2, None
                    )
                    staticFrequencyPairs[conId] = (
                        None
                        if frequency1 is None or frequency2 is None
                        else (frequency1, frequency2)
                    )
            else:
                frequency1 = TurboEditFrequency.frequency_hz(
                    conId, config.Phase1
                )
                frequency2 = TurboEditFrequency.frequency_hz(
                    conId, config.Phase2
                )
                staticFrequencyPairs[conId] = (
                    None
                    if frequency1 is None or frequency2 is None
                    else (frequency1, frequency2)
                )

        glonassFrequencyPairs: dict[
            str, tuple[float, float] | None
        ] = {}

        epochs: list[datetime] = []
        recordsBySatellite: dict[
            tuple[str, str], dict[int, TurboEditPoint]
        ] = {}
        phasePairBySatellite: dict[tuple[str, str], str] = {}
        glonassCdmaBySatellite: dict[tuple[str, str], bool] = {}
        availablePairCounts: dict[str, int] = {}
        scanPercent = CycleSlips._percent_reporter(
            progress, len(rinexFileContent) - startIndex, 0, 50,
        )

        index = startIndex
        while index < len(rinexFileContent):
            CycleSlips._throw_if_canceled(cancel_event)
            line = rinexFileContent[index]

            if not line.startswith(">"):
                index += 1
                continue

            if scanPercent is not None:
                scanPercent(index - startIndex)

            specialRecordCount = get_special_event_record_count(line)
            if specialRecordCount is not None:
                index += specialRecordCount + 1
                continue

            epochInfo = RinexUtils.ParseVisibilityEpoch(line)
            if epochInfo is None:
                index += 1
                continue

            currentEpoch = epochInfo.EpochDate
            epochPosition = len(epochs)
            epochs.append(currentEpoch)
            # Relative time retains subsecond spacing in the detector's float arithmetic.
            elapsedSeconds = (currentEpoch - epochs[0]).total_seconds()

            firstSatelliteIndex = index + 1
            afterEpochIndex = (
                firstSatelliteIndex + epochInfo.SatelliteCount
            )

            for satelliteIndex in range(
                firstSatelliteIndex,
                min(afterEpochIndex, len(rinexFileContent)),
            ):
                CycleSlips._throw_if_canceled(cancel_event)
                dataLine = rinexFileContent[satelliteIndex]
                if not CycleSlips._valid_satellite_line(dataLine):
                    continue

                # Reject unselected constellations before parsing all
                # observation fields. BeiDou needs the later ANTEX split into
                # C2/C3, so only skip C when neither generation is selected.
                rawSystem = dataLine[0:1]
                if rawSystem == "C":
                    if (
                        "C2" not in userSelectedSystems
                        and "C3" not in userSelectedSystems
                    ):
                        continue
                elif rawSystem not in userSelectedSystems:
                    continue

                # Satellite ID is always the first three RINEX columns;
                # TurboEdit does not need the LLI/SSI fields or the other
                # observation values in this record.
                satId = CycleSlips._normalize_satellite_id(
                    dataLine[0:3]
                )
                if satId is None:
                    continue

                if antex_prns is not None and satId not in antex_prns:
                    continue

                conId, beidouBlock = (
                    CycleSlips._resolve_constellation_group_and_block(
                        satId,
                        currentEpoch,
                        turboEditDateRangeIndex,
                    )
                )
                if conId not in userSelectedSystems:
                    continue

                preparedConfig = configuredObservationIndices.get(conId)
                if preparedConfig is None:
                    continue

                config, requiredIndices = preparedConfig
                values = CycleSlips._extract_turboedit_observations(
                    dataLine,
                    requiredIndices,
                )
                if values is None:
                    continue

                if apply_observation_bounds:
                    bounds = observation_bounds(satId.encode("ascii"), beidouBlock)
                    if bounds is not None:
                        (code_min, code_max), phase_limits = bounds
                        if not (
                            code_min <= values[config.Code1] <= code_max
                            and code_min <= values[config.Code2] <= code_max
                            and phase_within_bounds(values[config.Phase1], phase_limits)
                            and phase_within_bounds(values[config.Phase2], phase_limits)
                        ):
                            continue

                isGlonassCdma = False
                if conId == "R":
                    isGlonassCdma = glonassIsCdma

                    if glonassRequiresFdma:
                        if satId not in glonassFrequencyPairs:
                            glonassChannel = CycleSlips._glonass_channel(
                                satId,
                                glonassEphemeridesByPRN,
                            )
                            if glonassChannel is None:
                                glonassFrequencyPairs[satId] = None
                            else:
                                frequency1 = TurboEditFrequency.frequency_hz(
                                    conId,
                                    config.Phase1,
                                    glonassChannel,
                                )
                                frequency2 = TurboEditFrequency.frequency_hz(
                                    conId,
                                    config.Phase2,
                                    glonassChannel,
                                )
                                glonassFrequencyPairs[satId] = (
                                    None
                                    if frequency1 is None or frequency2 is None
                                    else (frequency1, frequency2)
                                )

                        frequencyPair = glonassFrequencyPairs[satId]
                    else:
                        frequencyPair = staticFrequencyPairs.get(conId)
                else:
                    frequencyPair = staticFrequencyPairs.get(conId)

                if frequencyPair is None:
                    continue

                frequency1, frequency2 = frequencyPair

                # Elevation affects both optional cutoff filtering and the
                # low-elevation weighting used by LFBMWA, so it is still
                # computed for every usable four-observation set.
                elevation = CycleSlips._satellite_elevation(
                    satId,
                    currentEpoch,
                    receiverPosition,
                    ephemeridesByPRN,
                    glonassEphemeridesByPRN,
                    beidouBlock,
                    ephemerisSearchByPRN,
                    glonassSearchByPRN,
                )

                if cutoff_input is not None:
                    if elevation is None or elevation < cutoff_input:
                        continue

                formed = TurboEditFrequency.form_observables(
                    values[config.Phase1],
                    values[config.Phase2],
                    values[config.Code1],
                    values[config.Code2],
                    frequency1,
                    frequency2,
                )
                if formed is None:
                    continue

                geometryFree, melbourneWubbena = formed
                key = (conId, satId)
                recordsBySatellite.setdefault(key, {})[
                    epochPosition
                ] = TurboEditPoint(
                    Epoch=currentEpoch,
                    Seconds=elapsedSeconds,
                    GeometryFree=geometryFree,
                    MelbourneWubbena=melbourneWubbena,
                    Elevation=elevation,
                )
                phasePairBySatellite[key] = config.PhasePair
                glonassCdmaBySatellite[key] = isGlonassCdma
                availablePairCounts[conId] = (
                    availablePairCounts.get(conId, 0) + 1
                )

            index = afterEpochIndex

        nominalInterval = CycleSlips._median_epoch_interval(epochs)
        rowsByConstellation: dict[str, list[TurboEditRow]] = {}
        cycleSlipFreeArcs: dict[
            tuple[str, str], list[CycleSlipFreeArc]
        ] = {}

        detectPercent = CycleSlips._percent_reporter(
            progress,
            sum(len(records) for records in recordsBySatellite.values()),
            50,
            98,
        )
        if detectPercent is not None:
            detectPercent(0)
        pointsChecked = 0

        for key, records in recordsBySatellite.items():
            CycleSlips._throw_if_canceled(cancel_event)
            if detectPercent is not None:
                detectPercent(pointsChecked)
                pointsChecked += len(records)
            conId, satId = key
            points: list[TurboEditPoint | None] = [
                records.get(epochIndex)
                for epochIndex in range(len(epochs))
            ]

            flaggedIndices = TurboEditDetector.detect(
                points,
                nominalInterval,
                threshold_profile,
            )

            if collect_cycle_slip_free_arcs:
                arcs = CycleSlips._build_cycle_slip_free_arcs(
                    conId,
                    satId,
                    phasePairBySatellite[key],
                    points,
                    flaggedIndices,
                )
                if arcs:
                    cycleSlipFreeArcs[key] = arcs

            for flaggedIndex in sorted(flaggedIndices):
                point = points[flaggedIndex]
                if point is None:
                    continue

                rowsByConstellation.setdefault(conId, []).append(
                    TurboEditRow(
                        Epoch=point.Epoch,
                        SatId=satId,
                        PhasePair=phasePairBySatellite[key],
                        Elevation=point.Elevation,
                        IsGlonassCdma=glonassCdmaBySatellite.get(
                            key,
                            False,
                        ),
                    )
                )

        if write_output:
            report = CycleSlipReport.BuildTurboEdit(
                filePath,
                rowsByConstellation,
                availablePairCounts,
                cutoff_input,
            )
            assert outputPath is not None
            outputPath.write_text(report, encoding="utf-8-sig")

        if progress is not None:
            progress(99)

        if collect_cycle_slip_free_arcs:
            return cycleSlipFreeArcs

        return None

