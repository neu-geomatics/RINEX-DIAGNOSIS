import asyncio
import math

from rinex_diagnosis.atxProcessor import atxProcessor
from rinex_diagnosis.BasicHandler import (
    ProcessingCanceled,
    get_special_event_record_count,
    progress_reporter,
)
from rinex_diagnosis.FrequencyData import FrequencyData
from rinex_diagnosis.FrequencyUtils import FrequencyUtils
from rinex_diagnosis.gVar import gVar
from rinex_diagnosis.ParseEpochLine import RinexUtils
from rinex_diagnosis.readHeader import readHeader
from rinex_diagnosis.rinex.observation_bounds import observation_bounds, phase_within_bounds


class FrequencyHandler:
    @staticmethod
    def satellite_is_visible(line, prn, system, block, header, configured) -> bool:
        requested = configured.get(system)
        if not requested:
            return True

        observations = RinexUtils.ParseDataLine(line.replace(",", "."))
        if observations is None:
            return False

        available = header.get(system, [])
        bounds = observation_bounds(prn.encode("ascii"), block)
        for code in requested:
            name = f"{system}_{code}"
            if name not in available:
                return False
            index = available.index(name)
            if index >= len(observations[1]):
                return False
            value = observations[1][index][0]
            if value == 0.0 or not math.isfinite(value):
                return False
            if bounds is not None:
                (code_min, code_max), phase_limits = bounds
                if code.startswith("C") and not code_min <= value <= code_max:
                    return False
                if code.startswith("L") and not phase_within_bounds(value, phase_limits):
                    return False
        return True

    @staticmethod
    async def Run(
        filePath: str,
        selectedSystems: list[str],
        cancel_event=None,
        dateRanges=None,
        antex_prns: frozenset[str] | None = None,
        progress=None,
    ) -> list[str]:
        headerOBStypes: dict[str, list[str]] = {}
        epochData: dict[
            str,
            dict[str, int],
        ] = {}

        EOFindex = 0
        result: list[str] = []
        obsTypesHeaderLines: list[str] = []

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

        try:
            throw_if_canceled()
            if progress is not None:
                progress(0)

            with open(
                filePath,
                "r",
                encoding="utf-8-sig",
            ) as file:
                rinexFileContent = file.read().splitlines()

            throw_if_canceled()

            countEOF = 0

            for line in rinexFileContent:
                throw_if_canceled()

                countEOF += 1

                if "END OF HEADER" in line:
                    EOFindex = countEOF
                    break

                if "SYS / # / OBS TYPES" in line:
                    obsTypesHeaderLines.append(line)

            sindex = EOFindex

            headerOBStypes = readHeader.getObservationTypes(
                obsTypesHeaderLines
            )

            headerOBStypes.pop("S", None)

            userOBStypes = FrequencyUtils.ResolveForHeader(
                FrequencyData.GetAllFrequencies(), headerOBStypes, selectedSystems,
            )

            hasInvalidEntry = any(
                len(freq) != 3
                for values in userOBStypes.values()
                for freq in values
            )

            if hasInvalidEntry:
                FrequencyHandler._HandleInvalidFrequencies()

            def worker() -> None:
                i = sindex
                scan = progress_reporter(
                    progress, len(rinexFileContent) - sindex, 0, 98,
                )

                while i < len(rinexFileContent):
                    throw_if_canceled()

                    currentLine = rinexFileContent[i]

                    if currentLine.startswith(">"):
                        specialRecordCount = (
                            get_special_event_record_count(
                                currentLine
                            )
                        )

                        if specialRecordCount is not None:
                            i += specialRecordCount + 1
                            continue

                        if scan is not None:
                            scan(i - sindex)
                        epochInfo = RinexUtils.ParseVisibilityEpoch(currentLine)
                        epochDate = epochInfo.EpochDate
                        satelliteCount = epochInfo.SatelliteCount

                        LLI_Satellites: list[str] = []  # noqa: F841

                        currentEpoch = epochInfo.Formatted

                        if currentEpoch not in epochData:
                            epochData[currentEpoch] = {}

                        for j in range(
                            i + 1,
                            i + satelliteCount + 1,
                        ):
                            throw_if_canceled()

                            dataSatiri = rinexFileContent[j]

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

                            rawPrn = dataSatiri[0:3]
                            system = rawPrn[0]
                            numberPart = rawPrn[1:].strip()

                            PRN = (
                                f"{system}"
                                f"{int(numberPart):02d}"
                            )

                            if antex_prns is not None and PRN not in antex_prns:
                                continue

                            satType = dataSatiri[0:1]

                            if satType == "S":
                                continue

                            beidouBlock = None
                            if satType == "C":
                                beidouBlock = (
                                    atxProcessor.GetCorrespondingBlock(
                                        activeDateRanges,
                                        epochDate,
                                        PRN,
                                    )
                                )

                                if beidouBlock is None:
                                    continue

                                if "BEIDOU-2" in beidouBlock:
                                    satType = "C2"

                                elif "BEIDOU-3" in beidouBlock:
                                    satType = "C3"

                                else:
                                    satType = "C"

                            if satType not in epochData[currentEpoch]:
                                epochData[currentEpoch][satType] = 0

                            if FrequencyHandler.satellite_is_visible(
                                dataSatiri, PRN, satType, beidouBlock, headerOBStypes, userOBStypes,
                            ):
                                epochData[currentEpoch][satType] += 1

                        i = i + satelliteCount

                    i += 1

                if scan is not None:
                    scan(len(rinexFileContent) - sindex)

            await asyncio.to_thread(worker)

        except ProcessingCanceled:
            raise

        except Exception as ex:
            result.append(
                "Error reading file: " + str(ex)
            )

        throw_if_canceled()

        result.append(
            "# Satellite Counts Where All Selected Frequencies Are Present"
        )

        epochWidth = max(map(len, epochData), default=19) + 1
        header = "Epoch".ljust(epochWidth)

        for system in selectedSystems:
            header += system.rjust(4)

        result.append(header)

        for epoch, values in epochData.items():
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

        if progress is not None:
            progress(99)
        return result

    @staticmethod
    def _HandleInvalidFrequencies() -> None:
        raise SystemExit(0)
