import asyncio
from datetime import datetime
from pathlib import Path

from rinex_diagnosis.atxProcessor import atxProcessor
from rinex_diagnosis.BasicHandler import (
    VISIBILITY_NAVIGATION_PERCENT,
    ProcessingCanceled,
    get_special_event_record_count,
    progress_reporter,
)
from rinex_diagnosis.calculateCutOff import calculateCutOff
from rinex_diagnosis.FrequencyData import FrequencyData
from rinex_diagnosis.FrequencyHandler import FrequencyHandler
from rinex_diagnosis.FrequencyUtils import FrequencyUtils
from rinex_diagnosis.gVar import gVar
from rinex_diagnosis.OrbFileMapper import OrbFileMapper
from rinex_diagnosis.ParseEpochLine import RinexUtils
from rinex_diagnosis.readHeader import readHeader
from rinex_diagnosis.RinexNavParser import RinexNavParser


class FrequencyCutoffHandler:
    @staticmethod
    async def Run(
        filePath: str,
        cutoff_input: int,
        selectedSystems: list[str],
        createNewRinex: bool = False,
        cancel_event=None,
        dateRanges=None,
        antex_prns: frozenset[str] | None = None,
        progress=None,
    ) -> list[str]:
        activeDateRanges = (
            gVar.dateRanges
            if dateRanges is None
            else dateRanges
        )

        def throw_if_canceled() -> None:
            if (
                cancel_event is not None
                and cancel_event.is_set()
            ):
                raise ProcessingCanceled()

        def find_closest_ephemeris(
            candidates,
            targetEpoch: datetime,
        ):
            closest = None
            closestSeconds = None

            for candidate in candidates:
                differenceSeconds = abs(
                    (
                        candidate.Epoch
                        - targetEpoch
                    ).total_seconds()
                )

                if (
                    closestSeconds is None
                    or differenceSeconds
                    < closestSeconds
                ):
                    closest = candidate
                    closestSeconds = differenceSeconds

            return closest

        def worker() -> list[str]:
            rinexFolder = str(
                Path(filePath).parent
            )
            headerOBStypes: dict[
                str,
                list[str],
            ] = {}
            epochData: dict[
                str,
                dict[str, int],
            ] = {}
            result: list[str] = []
            obsTypesHeaderLines: list[str] = []
            orbitfolder = str(
                Path(rinexFolder)
                / "navdata"
            )
            newRinex: list[str] = []
            rinexFileName = Path(
                filePath
            ).name
            mapper = OrbFileMapper(
                orbitfolder
            )
            EOFindex = 0

            # Original C# performs this first full read before
            # determining the first epoch and navigation file.
            throw_if_canceled()
            if progress is not None:
                progress(0)

            with open(
                filePath,
                "r",
                encoding="utf-8-sig",
            ) as file:
                rinexFileContent = (
                    file.read().splitlines()
                )

            firstEpoch = None

            for line in rinexFileContent:
                throw_if_canceled()

                if line.startswith(">"):
                    if (
                        get_special_event_record_count(
                            line
                        )
                        is not None
                    ):
                        continue

                    firstEpoch = (
                        RinexUtils.ParseVisibilityEpoch(
                            line
                        )
                    )

                    if firstEpoch is not None:
                        break

            if firstEpoch is None:
                result.append(
                    "Error: No epoch lines found "
                    "in observation file."
                )
                return result

            navDataFilePath = (
                mapper.GetFileForDate(
                    firstEpoch.EpochDate
                )
            )

            if (
                not navDataFilePath
                or not Path(
                    navDataFilePath
                ).is_file()
            ):
                result.append(
                    "Error: Navigation data file "
                    "not found for "
                    + firstEpoch.EpochDate.strftime(
                        "%Y-%m-%d"
                    )
                    + "."
                )
                return result

            try:
                # The C# handler reads the observation file a
                # second time at the start of the processing block.
                throw_if_canceled()

                with open(
                    filePath,
                    "r",
                    encoding="utf-8-sig",
                ) as file:
                    rinexFileContent = (
                        file.read().splitlines()
                    )

                countEOF = 0

                Ephemerides = (
                    RinexNavParser.LoadEphemerides(
                        navDataFilePath
                    )
                )
                GlonassEphemerides = (
                    RinexNavParser
                    .LoadGlonassEphemerides(
                        navDataFilePath
                    )
                )

                # Approved Python performance adaptation used in
                # BasicCutoffHandler: preserve source ordering but
                # group records by PRN once instead of filtering the
                # complete navigation list for every satellite/epoch.
                EphemeridesByPRN: dict[
                    str,
                    list,
                ] = {}

                for eph in Ephemerides:
                    EphemeridesByPRN.setdefault(
                        eph.PRN,
                        [],
                    ).append(eph)

                GlonassEphemeridesByPRN: dict[
                    str,
                    list,
                ] = {}

                for eph in GlonassEphemerides:
                    GlonassEphemeridesByPRN.setdefault(
                        eph.PRN,
                        [],
                    ).append(eph)

                receiverX = 0.0
                receiverY = 0.0
                receiverZ = 0.0

                for line in rinexFileContent:
                    throw_if_canceled()

                    newRinex.append(line)
                    countEOF += 1

                    if "END OF HEADER" in line:
                        EOFindex = countEOF
                        break

                    if "SYS / # / OBS TYPES" in line:
                        obsTypesHeaderLines.append(
                            line
                        )

                    if "APPROX POSITION XYZ" in line:
                        parts = line.strip().split()

                        if len(parts) >= 4:
                            receiverX = float(
                                parts[0]
                            )
                            receiverY = float(
                                parts[1]
                            )
                            receiverZ = float(
                                parts[2]
                            )

                sindex = EOFindex
                headerOBStypes = (
                    readHeader.getObservationTypes(
                        obsTypesHeaderLines
                    )
                )
                headerOBStypes.pop(
                    "S",
                    None,
                )

                userOBStypes = FrequencyUtils.ResolveForHeader(
                    FrequencyData.GetAllFrequencies(), headerOBStypes, selectedSystems,
                )

                # Original C# only shows a warning here and then
                # continues processing. Qt GUI calls are intentionally
                # not made from this worker thread; keep the same
                # non-blocking processing semantics.
                hasInvalidEntry = any(
                    len(freq) != 3
                    for values in userOBStypes.values()
                    for freq in values
                )
                _ = hasInvalidEntry

                i = sindex
                if progress is not None:
                    progress(VISIBILITY_NAVIGATION_PERCENT)
                scan = progress_reporter(
                    progress, len(rinexFileContent) - sindex,
                    VISIBILITY_NAVIGATION_PERCENT, 98,
                )

                while i < len(
                    rinexFileContent
                ):
                    throw_if_canceled()

                    currentLine = (
                        rinexFileContent[i]
                    )
                    epochDate = datetime.min

                    if currentLine.startswith(">"):
                        specialRecordCount = (
                            get_special_event_record_count(
                                currentLine
                            )
                        )

                        if specialRecordCount is not None:
                            if createNewRinex:
                                newRinex.extend(
                                    rinexFileContent[
                                        i : i + specialRecordCount + 1
                                    ]
                                )

                            i += specialRecordCount + 1
                            continue

                        epochBlock: list[str] = []
                        epochBlock.append(
                            currentLine
                        )
                        if scan is not None:
                            scan(i - sindex)
                        epochInfo = RinexUtils.ParseVisibilityEpoch(currentLine)
                        epochDate = epochInfo.EpochDate
                        satelliteCount = epochInfo.SatelliteCount

                        LLI_Satellites: list[str] = []  # noqa: F841

                        currentEpoch = epochInfo.Formatted

                        if (
                            currentEpoch
                            not in epochData
                        ):
                            epochData[
                                currentEpoch
                            ] = {}

                        for j in range(
                            i + 1,
                            i + satelliteCount + 1,
                        ):
                            throw_if_canceled()

                            dataSatiri = (
                                rinexFileContent[j]
                            )
                            payload = (
                                dataSatiri[3:]
                                if len(dataSatiri) > 3
                                else ""
                            )
                            hasAlphaInPayload = any(
                                character.isalpha()
                                for character in payload
                            )

                            if (
                                not dataSatiri.strip()
                                or len(dataSatiri) < 3
                                or hasAlphaInPayload
                            ):
                                continue

                            rawPrn = (
                                rinexFileContent[j][0:3]
                            )
                            system = rawPrn[0]
                            numberPart = (
                                rawPrn[1:].strip()
                            )
                            PRN = (
                                f"{system}"
                                f"{int(numberPart):02d}"
                            )

                            if antex_prns is not None and PRN not in antex_prns:
                                continue

                            beidouBlock = None

                            if PRN.startswith("C"):
                                beidouBlock = (
                                    atxProcessor
                                    .GetCorrespondingBlock(
                                        activeDateRanges,
                                        epochDate,
                                        PRN,
                                    )
                                )

                                if (
                                    RinexNavParser
                                    .GetBeiDouOrbitTypeFromBlock(
                                        beidouBlock
                                    )
                                    is None
                                ):
                                    continue

                            sat_x = 0.0
                            sat_y = 0.0
                            sat_z = 0.0

                            if PRN.startswith("R"):
                                candidates = (
                                    GlonassEphemeridesByPRN
                                    .get(
                                        PRN,
                                        (),
                                    )
                                )
                                eph = (
                                    find_closest_ephemeris(
                                        candidates,
                                        epochDate,
                                    )
                                )

                                if eph is not None:
                                    (
                                        sat_x,
                                        sat_y,
                                        sat_z,
                                    ) = (
                                        RinexNavParser
                                        .ComputeRECEF(
                                            eph,
                                            epochDate,
                                        )
                                    )

                            else:
                                candidates = (
                                    EphemeridesByPRN.get(
                                        PRN,
                                        (),
                                    )
                                )
                                eph = (
                                    find_closest_ephemeris(
                                        candidates,
                                        epochDate,
                                    )
                                )

                                if eph is not None:
                                    (
                                        sat_x,
                                        sat_y,
                                        sat_z,
                                    ) = (
                                        (
                                            RinexNavParser
                                            .ComputeECEF(
                                                eph,
                                                epochDate,
                                                beidouBlock,
                                            )
                                            if PRN.startswith("C")
                                            else RinexNavParser
                                            .ComputeECEF(
                                                eph,
                                                epochDate,
                                            )
                                        )
                                    )

                            satType = (
                                rinexFileContent[j][0:1]
                            )

                            if satType == "S":
                                continue

                            if satType == "C":
                                if beidouBlock is not None:
                                    if "BEIDOU-2" in beidouBlock:
                                        satType = "C2"
                                    elif "BEIDOU-3" in beidouBlock:
                                        satType = "C3"
                                    else:
                                        satType = "C"

                            if (
                                satType
                                not in epochData[
                                    currentEpoch
                                ]
                            ):
                                epochData[
                                    currentEpoch
                                ][satType] = 0

                            cutoff = (
                                calculateCutOff.calculate(
                                    sat_x * 1000,
                                    sat_y * 1000,
                                    sat_z * 1000,
                                    receiverX,
                                    receiverY,
                                    receiverZ,
                                    epochDate,
                                    PRN,
                                )
                            )

                            belowCutOff = (
                                cutoff < cutoff_input
                            )

                            if not belowCutOff:
                                # C# adds every satellite above the
                                # cutoff to the optional new RINEX,
                                # regardless of frequency availability.
                                epochBlock.append(
                                    rinexFileContent[j]
                                )

                                if FrequencyHandler.satellite_is_visible(
                                    rinexFileContent[j], PRN, satType, beidouBlock,
                                    headerOBStypes, userOBStypes,
                                ):
                                    epochData[
                                        currentEpoch
                                    ][satType] += 1
                            else:
                                continue

                        i = i + satelliteCount

                        newSatCountEpoch = (
                            len(epochBlock) - 1
                        )
                        newCountStr = str(
                            newSatCountEpoch
                        ).rjust(3)
                        originalEpochLine = (
                            epochBlock[0]
                        )
                        chars = list(
                            originalEpochLine
                        )
                        chars[32] = newCountStr[0]
                        chars[33] = newCountStr[1]
                        chars[34] = newCountStr[2]
                        epochBlock[0] = "".join(
                            chars
                        )
                        newRinex.extend(
                            epochBlock
                        )

                    i += 1

                if scan is not None:
                    scan(len(rinexFileContent) - sindex)

            except ProcessingCanceled:
                raise

            except Exception as ex:
                result.append(
                    "Error reading file: "
                    + str(ex)
                )

            throw_if_canceled()

            result.append(
                "# SATELLITE NUMBER BASED ON "
                "FREQUENCY + CUTOFF: "
                + str(cutoff_input)
            )
            epochWidth = max(map(len, epochData), default=19) + 1
            header = "Epoch".ljust(epochWidth)

            for system in selectedSystems:
                header += system.rjust(4)

            result.append(header)

            for epoch, values in (
                epochData.items()
            ):
                throw_if_canceled()

                line = epoch.ljust(epochWidth)

                for system in selectedSystems:
                    value = (
                        str(values[system])
                        if system in values
                        else "0"
                    )
                    line += value.rjust(4)

                result.append(line)

            if createNewRinex:
                # Preserved for structural parity only. The Python
                # Tab 2 workflow always passes False by design.
                outputPath = (
                    Path(rinexFolder)
                    / "Frequency+Cutoff"
                    / rinexFileName
                )
                outputPath.write_text(
                    "\n".join(newRinex)
                    + "\n",
                    encoding="utf-8",
                )

            if progress is not None:
                progress(99)
            return result

        return await asyncio.to_thread(
            worker
        )

    @staticmethod
    def ParseSp3File(
        sp3FileContentInterpolated: list[str],
    ) -> dict[
        str,
        dict[
            datetime,
            list[float],
        ],
    ]:
        satellitePositions: dict[
            str,
            dict[
                datetime,
                list[float],
            ],
        ] = {}
        currentEpoch = datetime.min

        for line in sp3FileContentInterpolated:
            if line.startswith("*"):
                year = int(line[2:6])
                month = int(line[7:9])
                day = int(line[10:12])
                hour = int(line[13:15])
                minute = int(line[16:18])
                second = float(line[19:21])
                currentEpoch = datetime(
                    year,
                    month,
                    day,
                    hour,
                    minute,
                    int(second),
                )

            elif (
                line.startswith("P")
                and currentEpoch
                != datetime.min
            ):
                pLine = line.split()
                prn = pLine[0]
                x = float(pLine[1])
                y = float(pLine[2])
                z = float(pLine[3])

                if (
                    prn
                    not in satellitePositions
                ):
                    satellitePositions[
                        prn
                    ] = {}

                satellitePositions[
                    prn
                ][currentEpoch] = [
                    x,
                    y,
                    z,
                ]

        return satellitePositions
