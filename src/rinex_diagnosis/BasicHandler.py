import asyncio

from rinex_diagnosis.atxProcessor import atxProcessor
from rinex_diagnosis.gVar import gVar
from rinex_diagnosis.ParseEpochLine import RinexUtils


class ProcessingCanceled(Exception):
    pass


# GNSS Visibility per-file percentages: the cut-off scans reach this value
# once the broadcast navigation file is loaded; every scan reports up to 98
# while reading epochs, then 99 when its result lines are ready.
VISIBILITY_NAVIGATION_PERCENT = 5


def progress_reporter(progress, total, first, last):
    """Map positions 0..total onto first..last percent; report rising values only.

    ``first`` itself is not reported: the caller already reported it.
    """
    if progress is None:
        return None
    total = max(total, 1)
    reported = first

    def report(position):
        nonlocal reported
        percent = first + min(position, total) * (last - first) // total
        if percent > reported:
            reported = percent
            progress(percent)

    return report


def get_special_event_record_count(line: str) -> int | None:
    """Return the number of following special records for RINEX event flags >= 2."""
    if not line.startswith(">") or len(line) < 32:
        return None

    eventFlagText = line[31:32].strip()

    if not eventFlagText:
        return None

    try:
        eventFlag = int(eventFlagText)
    except ValueError:
        return None

    if eventFlag < 2:
        return None

    recordCountText = (
        line[32:35].strip()
        if len(line) >= 35
        else line[32:].strip()
    )

    if not recordCountText:
        return 0

    try:
        return int(recordCountText)
    except ValueError:
        return 0


class BasicHandler:
    @staticmethod
    async def Run(
        filePath: str,
        selectedSystems: list[str],
        cancel_event=None,
        dateRanges=None,
        antex_prns: frozenset[str] | None = None,
        progress=None,
    ) -> list[str]:
        def throw_if_canceled() -> None:
            if (
                cancel_event is not None
                and cancel_event.is_set()
            ):
                raise ProcessingCanceled()

        activeDateRanges = (
            gVar.dateRanges
            if dateRanges is None
            else dateRanges
        )

        def worker() -> list[str]:
            epochData: dict[
                str,
                dict[str, int],
            ] = {}

            EOFindex = 0
            result: list[str] = []

            try:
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

                throw_if_canceled()

                countEOF = 0

                for line in rinexFileContent:
                    throw_if_canceled()

                    countEOF += 1

                    if "END OF HEADER" in line:
                        EOFindex = countEOF
                        break

                sindex = EOFindex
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
                        epochInfo = RinexUtils.ParseVisibilityEpoch(
                            currentLine
                        )

                        epochDate = epochInfo.EpochDate

                        if (
                            epochDate.hour == 8
                            and epochDate.minute == 0
                            and epochDate.second == 30
                        ):
                            pass

                        satelliteCount = epochInfo.SatelliteCount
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

                            if satType == "C":
                                beidouBlock = (
                                    atxProcessor
                                    .GetCorrespondingBlock(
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

                            if (
                                satType
                                not in epochData[currentEpoch]
                            ):
                                epochData[currentEpoch][satType] = 0

                            epochData[currentEpoch][satType] += 1

                        i = i + satelliteCount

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
                return result

            throw_if_canceled()

            result.append(
                "# SATELLITE NUMBER BASED ON PRN ONLY"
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

        return await asyncio.to_thread(worker)
