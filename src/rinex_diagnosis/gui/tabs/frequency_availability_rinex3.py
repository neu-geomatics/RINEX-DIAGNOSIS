import math
import os
import re
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

from rinex_diagnosis.atxProcessor import atxProcessor
from rinex_diagnosis.gui.tabs.epoch_availability_cutoff import (
    EpochAvailabilityCutoffError,
    EpochAvailabilityCutoffEvaluator,
)
from rinex_diagnosis.gVar import gVar

_TICKS_PER_SECOND = 10_000_000
_TICKS_PER_DAY = 86400 * _TICKS_PER_SECOND
_BDS3_GEO_PRNS = {"C01", "C02", "C03", "C04"}
_B1I_B3I_SIGNALS = {"2I", "2Q", "2X", "6I", "6Q", "6X"}


def _substring(text: str, start: int, length: int) -> str:
    if start < 0 or length < 0 or start + length > len(text):
        raise IndexError("Substring extends beyond string length.")
    return text[start : start + length]


def _readline(reader) -> str | None:
    line = reader.readline()
    if line == "":
        return None
    return line.rstrip("\r\n")


def _datetime_to_ticks(value: datetime) -> int:
    days = value.toordinal() - 1
    seconds = value.hour * 3600 + value.minute * 60 + value.second
    return (
        days * _TICKS_PER_DAY
        + seconds * _TICKS_PER_SECOND
        + value.microsecond * 10
    )


def _ticks_to_datetime(ticks: int) -> datetime:
    days, remainder = divmod(ticks, _TICKS_PER_DAY)
    seconds, subsecond_ticks = divmod(remainder, _TICKS_PER_SECOND)
    microseconds = subsecond_ticks // 10
    return datetime.min + timedelta(
        days=days,
        seconds=seconds,
        microseconds=microseconds,
    )


def _format_timespan(total_ticks: int) -> str:
    days, remainder = divmod(total_ticks, _TICKS_PER_DAY)
    hours, remainder = divmod(remainder, 3600 * _TICKS_PER_SECOND)
    minutes, remainder = divmod(remainder, 60 * _TICKS_PER_SECOND)
    seconds = remainder // _TICKS_PER_SECOND
    return f"{days}-{hours:02d}:{minutes:02d}:{seconds:02d}"


def _contains_key_csharp(mapping: dict, key) -> bool:
    if key is None:
        raise ValueError("Value cannot be null. Parameter name: key")
    return key in mapping


class FrequencyAvailabilityCancelled(Exception):
    pass


class FrequencyAvailabilityRinex3Mixin:
    def _CancellationRequested(self) -> bool:
        cancelEvent = getattr(self, "_cancel_event", None)
        return cancelEvent is not None and cancelEvent.is_set()

    def _ThrowIfCancellationRequested(self) -> None:
        if self._CancellationRequested():
            raise FrequencyAvailabilityCancelled()

    def _EpochsOnlyChecked(self) -> bool:
        if hasattr(self, "_processing_epochs_only"):
            return self._processing_epochs_only

        return self.epochs_only_radio.isChecked()

    def _EpochsFrequenciesChecked(self) -> bool:
        if hasattr(self, "_processing_epochs_frequencies"):
            return self._processing_epochs_frequencies

        return self.epochs_frequencies_radio.isChecked()

    def _CutoffEnabled(self) -> bool:
        if hasattr(self, "_processing_cutoff_enabled"):
            return self._processing_cutoff_enabled

        cutoffCheckbox = getattr(self, "cutoff_checkbox", None)
        return (
            cutoffCheckbox is not None
            and cutoffCheckbox.isChecked()
        )

    def _CutoffInput(self) -> int:
        if hasattr(self, "_processing_cutoff_input"):
            return int(self._processing_cutoff_input)

        cutoffEdit = getattr(self, "cutoff_edit", None)
        if cutoffEdit is None:
            return 0

        return int(cutoffEdit.text())

    def IncrementCount(
        self,
        data: dict[str, dict[str, dict[str, int]]],
        constellationID: str,
        satelliteID: str,
        frequencyName: str,
    ) -> None:
        if satelliteID not in data[constellationID][frequencyName]:
            data[constellationID][frequencyName][satelliteID] = 0

        data[constellationID][frequencyName][satelliteID] += 1

    def ProcessRinex3(
        self,
        file: str,
        index: int,
    ) -> tuple[list[str] | None, list[str] | None]:
        self._ThrowIfCancellationRequested()

        qzss_defined_1 = datetime(2023, 1, 1)
        qzss_defined_2 = datetime(2022, 3, 22)

        rectype = "N/A"
        anttype = "N/A"

        AvailabilityOutputLines: list[str] = []
        MissingOutputLines: list[str] = []
        frequencyDictionary: dict[str, list[str]] = {}
        frequencyCharLength = 16

        fileExtension = Path(file).suffix.upper()
        rinexFile = ""
        compressedFile = False

        if fileExtension == ".CRX" or re.fullmatch(r"\.\d{2}D", fileExtension):
            self._ThrowIfCancellationRequested()

            completed = subprocess.run(
                [gVar.Crx2RnxPath, "-f", file],
                check=False,
            )

            if completed.returncode in (0, 2):
                rinexFile = str(Path(file).with_suffix(".rnx"))
                compressedFile = True
            else:
                return None, None
        else:
            rinexFile = file

        totalBytes = os.path.getsize(rinexFile)
        bytesRead = 0
        bytesRead2 = 0
        epochsAsDateTime: list[datetime] = []
        epochsAsTicks: list[int] = []
        allEpochsAsTicks: list[int] = []

        self.UpdateStatus(index, "Working...", "", "")

        observationInterval = 0.0
        receiverX = 0.0
        receiverY = 0.0
        receiverZ = 0.0
        cutoffEvaluator: EpochAvailabilityCutoffEvaluator | None = None

        with open(
            rinexFile,
            "r",
            encoding="utf-8-sig",
            newline=None,
        ) as reader:
            currentLine = None
            obsTypesHeaderLines: list[str] = []

            while True:
                self._ThrowIfCancellationRequested()
                currentLine = _readline(reader)

                if currentLine is None:
                    break

                if "END OF HEADER" in currentLine:
                    break

                if "INTERVAL" in currentLine:
                    observationInterval = float(currentLine.split()[0])

                if (
                    "SYS / # / OBS TYPES" in currentLine
                    or "TYPES OF OBSERV" in currentLine
                ):
                    obsTypesHeaderLines.append(currentLine)

                if "REC #" in currentLine:
                    receiver = _substring(currentLine, 20, 40)
                    if receiver.strip():
                        rectype = receiver

                if "ANT #" in currentLine:
                    antenna = _substring(currentLine, 20, 40)
                    if antenna.strip():
                        anttype = antenna

                if "APPROX POSITION XYZ" in currentLine:
                    parts = currentLine.strip().split()
                    if len(parts) >= 3:
                        receiverX = float(parts[0])
                        receiverY = float(parts[1])
                        receiverZ = float(parts[2])

            frequencyDictionary = self.parseObservationFrequencies2dataSet(
                obsTypesHeaderLines
            )
            unsupported3g = {
                key for key in frequencyDictionary.get("C3", ())
                if key[-2:] not in _B1I_B3I_SIGNALS
            }
            limited3gPrns: set[str] = set()
            atxIndex = atxProcessor.BuildRangeIndex(self._AtxDateRanges())

            CountedFrequencies = self.parseObservationFrequenciesFromRinex3Header(
                obsTypesHeaderLines
            )
            TotalFrequencies = self.parseObservationFrequenciesFromRinex3Header(
                obsTypesHeaderLines
            )
            MissingFrequencies = self.parseObservationFrequenciesMissing(
                obsTypesHeaderLines
            )

            while True:
                self._ThrowIfCancellationRequested()
                currentLine = _readline(reader)

                if currentLine is None:
                    break

                if self._EpochsOnlyChecked():
                    bytesRead2 += len(currentLine)

                    if bytesRead2 % 10000 == 0:
                        progress = int((bytesRead2 / float(totalBytes)) * 100)
                        self.UpdateProgress(index, progress)

                if currentLine.startswith(">"):
                    try:
                        year = int(_substring(currentLine, 1, 5))
                        month = int(_substring(currentLine, 6, 3))
                        day = int(_substring(currentLine, 9, 3))
                        hour = int(_substring(currentLine, 12, 3))
                        minute = int(_substring(currentLine, 15, 3))
                        second = float(_substring(currentLine, 18, 11))
                        epochFlag = int(_substring(currentLine, 29, 3))
                        satelliteCount = int(_substring(currentLine, 32, 3))

                        if epochFlag == 0:
                            secondInt = math.floor(second)
                            fractional = second - secondInt
                            fractionalTicks = int(
                                round(fractional * _TICKS_PER_SECOND)
                            )

                            baseDate = datetime(
                                year,
                                month,
                                day,
                                hour,
                                minute,
                                secondInt,
                            )
                            epochTicks = (
                                _datetime_to_ticks(baseDate)
                                + fractionalTicks
                            )
                            epochDate = _ticks_to_datetime(epochTicks)

                            if self._CutoffEnabled():
                                allEpochsAsTicks.append(epochTicks)
                            else:
                                epochsAsDateTime.append(epochDate)
                                epochsAsTicks.append(epochTicks)
                        else:
                            continue

                        epochAcceptedByCutoff = False

                        if (
                            self._CutoffEnabled()
                            and cutoffEvaluator is None
                        ):
                            cutoffEvaluator = (
                                EpochAvailabilityCutoffEvaluator(
                                    file,
                                    epochDate,
                                    self._CutoffInput(),
                                    receiverX,
                                    receiverY,
                                    receiverZ,
                                )
                            )

                        if (
                            self._EpochsFrequenciesChecked()
                            or self._CutoffEnabled()
                        ):
                            for satelliteIndex in range(satelliteCount):
                                if (satelliteIndex & 0x0F) == 0:
                                    self._ThrowIfCancellationRequested()

                                satelliteDataLine = _readline(reader)

                                if satelliteDataLine is None:
                                    continue

                                if self._EpochsOnlyChecked():
                                    bytesRead2 += len(satelliteDataLine)

                                if not satelliteDataLine.strip():
                                    continue

                                if len(satelliteDataLine) < 3:
                                    continue

                                dataSatiri = satelliteDataLine
                                payload = (
                                    dataSatiri[3:]
                                    if len(dataSatiri) > 3
                                    else ""
                                )
                                hasAlphaInPayload = any(
                                    character.isalpha()
                                    for character in payload
                                )

                                if hasAlphaInPayload:
                                    continue

                                if bytesRead % 10000 == 0:
                                    progress = int(
                                        (bytesRead / float(totalBytes))
                                        * 100
                                    )
                                    self.UpdateProgress(index, progress)

                                bytesRead += len(satelliteDataLine)

                                if self._CutoffEnabled():
                                    if cutoffEvaluator is None:
                                        raise EpochAvailabilityCutoffError(
                                            "Cut-off evaluator was not initialized."
                                        )

                                    try:
                                        aboveCutoff = (
                                            cutoffEvaluator.is_above_cutoff(
                                                satelliteDataLine,
                                                epochDate,
                                            )
                                        )
                                    except Exception as ex:
                                        if isinstance(
                                            ex,
                                            EpochAvailabilityCutoffError,
                                        ):
                                            raise

                                        raise EpochAvailabilityCutoffError(
                                            "Error computing satellite cut-off "
                                            "for "
                                            + satelliteDataLine[0:3].strip()
                                            + "."
                                        ) from ex

                                    if not aboveCutoff:
                                        continue

                                    epochAcceptedByCutoff = True

                                if not self._EpochsFrequenciesChecked():
                                    continue

                                constellationID = _substring(
                                    satelliteDataLine,
                                    0,
                                    1,
                                )
                                satelliteID = self.NormalizeRinex3SatelliteId(
                                    _substring(satelliteDataLine, 0, 3)
                                )
                                constellationID = self.ResolveRinex3ConstellationId(
                                    constellationID,
                                    epochDate,
                                    satelliteID,
                                    atxIndex,
                                )

                                if constellationID not in frequencyDictionary:
                                    continue

                                limited3g = False
                                if constellationID == "C3" and satelliteID in _BDS3_GEO_PRNS:
                                    block = atxProcessor.GetCorrespondingBlock(
                                        atxIndex, epochDate, satelliteID
                                    ).upper()
                                    limited3g = block == "C-BEIDOU-3G" or block.startswith("C-BEIDOU-3G-")
                                    if limited3g:
                                        limited3gPrns.add(satelliteID)

                                frequencyIndex = 0
                                expectedFrequencyCount = len(
                                    frequencyDictionary[constellationID]
                                )

                                j = 3
                                while (
                                    j < len(satelliteDataLine)
                                    and frequencyIndex < expectedFrequencyCount
                                ):
                                    frequencyName = frequencyDictionary[
                                        constellationID
                                    ][frequencyIndex]
                                    if limited3g and frequencyName in unsupported3g:
                                        frequencyIndex += 1
                                        j += frequencyCharLength
                                        continue
                                    substringLength = min(
                                        frequencyCharLength,
                                        len(satelliteDataLine) - j,
                                    )
                                    frequencySlot = _substring(
                                        satelliteDataLine,
                                        j,
                                        substringLength,
                                    )
                                    frequencyString = (
                                        _substring(frequencySlot, 0, 14)
                                        if len(frequencySlot) > 14
                                        else frequencySlot
                                    )
                                    frequencyValue = (
                                        math.nan
                                        if not frequencyString.strip()
                                        else float(frequencyString)
                                    )

                                    if (
                                        math.isnan(frequencyValue)
                                        or frequencyValue == 0
                                    ):
                                        self.IncrementCount(
                                            TotalFrequencies,
                                            constellationID,
                                            satelliteID,
                                            frequencyName,
                                        )

                                        if (
                                            satelliteID
                                            not in MissingFrequencies[
                                                constellationID
                                            ][frequencyName]
                                        ):
                                            MissingFrequencies[
                                                constellationID
                                            ][frequencyName][satelliteID] = []

                                        MissingFrequencies[constellationID][
                                            frequencyName
                                        ][satelliteID].append(epochDate)
                                    else:
                                        self.IncrementCount(
                                            CountedFrequencies,
                                            constellationID,
                                            satelliteID,
                                            frequencyName,
                                        )
                                        self.IncrementCount(
                                            TotalFrequencies,
                                            constellationID,
                                            satelliteID,
                                            frequencyName,
                                        )

                                    frequencyIndex += 1
                                    j += frequencyCharLength

                                while (
                                    frequencyIndex
                                    < expectedFrequencyCount
                                ):
                                    frequencyName = frequencyDictionary[
                                        constellationID
                                    ][frequencyIndex]
                                    if limited3g and frequencyName in unsupported3g:
                                        frequencyIndex += 1
                                        continue
                                    self.IncrementCount(
                                        TotalFrequencies,
                                        constellationID,
                                        satelliteID,
                                        frequencyName,
                                    )

                                    if (
                                        satelliteID
                                        not in MissingFrequencies[
                                            constellationID
                                        ][frequencyName]
                                    ):
                                        MissingFrequencies[constellationID][
                                            frequencyName
                                        ][satelliteID] = []

                                    MissingFrequencies[constellationID][
                                        frequencyName
                                    ][satelliteID].append(epochDate)
                                    frequencyIndex += 1

                        if (
                            self._CutoffEnabled()
                            and epochAcceptedByCutoff
                        ):
                            epochsAsDateTime.append(epochDate)
                            epochsAsTicks.append(epochTicks)

                    except FrequencyAvailabilityCancelled:
                        raise

                    except EpochAvailabilityCutoffError:
                        raise

                    except Exception:
                        continue

                numberOfEpochsToCheck = 20
                intervalEpochsAsTicks = (
                    allEpochsAsTicks
                    if self._CutoffEnabled()
                    else epochsAsTicks
                )

                if (
                    observationInterval == 0
                    and len(intervalEpochsAsTicks)
                    == numberOfEpochsToCheck + 1
                ):
                    intervalDifferences = [
                        (
                            intervalEpochsAsTicks[i]
                            - intervalEpochsAsTicks[i - 1]
                        )
                        / _TICKS_PER_SECOND
                        for i in range(1, numberOfEpochsToCheck + 1)
                    ]

                    positiveDifferences = [
                        value for value in intervalDifferences if value > 0
                    ]

                    observationInterval = (
                        min(positiveDifferences) if positiveDifferences else 0.0
                    )

            self._ThrowIfCancellationRequested()
            epochsAsTicks.sort()
            allEpochsAsTicks.sort()

            timelineEpochsAsTicks = (
                allEpochsAsTicks
                if self._CutoffEnabled()
                else epochsAsTicks
            )

            firstEpochTicks = 0
            lastEpochTicks = 0
            firstEpoch = datetime.min
            totalObservationDuration = ""
            availableEpochsRatio = 0.0
            missing_epochs: list[datetime] = []
            missingList2: list[tuple[datetime, datetime]] = []

            if (
                len(timelineEpochsAsTicks) > 0
                and observationInterval > 0
            ):
                stepTicks = int(round(observationInterval * _TICKS_PER_SECOND))

                normalizedTicksList: list[int] = []

                for epochIndex, epochTicks in enumerate(epochsAsTicks):
                    if (epochIndex & 0xFF) == 0:
                        self._ThrowIfCancellationRequested()

                    deltaTicks = epochTicks - firstEpochTicks
                    snappedSteps = int(round(deltaTicks / stepTicks))
                    normalizedTicks = firstEpochTicks + snappedSteps * stepTicks
                    normalizedTicksList.append(normalizedTicks)

                epochsAsTicks = sorted(set(normalizedTicksList))
                epochsAsDateTime = [
                    _ticks_to_datetime(value) for value in epochsAsTicks
                ]

                normalizedTimelineTicks: list[int] = []

                for epochIndex, epochTicks in enumerate(
                    timelineEpochsAsTicks
                ):
                    if (epochIndex & 0xFF) == 0:
                        self._ThrowIfCancellationRequested()

                    deltaTicks = epochTicks - firstEpochTicks
                    snappedSteps = int(round(deltaTicks / stepTicks))
                    normalizedTicks = firstEpochTicks + snappedSteps * stepTicks
                    normalizedTimelineTicks.append(normalizedTicks)

                timelineEpochsAsTicks = sorted(
                    set(normalizedTimelineTicks)
                )

                firstEpochTicks = timelineEpochsAsTicks[0]
                lastEpochTicks = timelineEpochsAsTicks[-1]
                firstEpoch = _ticks_to_datetime(firstEpochTicks)

                availableEpochTicks = set(epochsAsTicks)
                timeSpan2 = timedelta(seconds=stepTicks / _TICKS_PER_SECOND)
                currentTimeTicks = firstEpochTicks
                expectedEpochIndex = 0

                while currentTimeTicks <= lastEpochTicks:
                    if (expectedEpochIndex & 0xFF) == 0:
                        self._ThrowIfCancellationRequested()

                    if currentTimeTicks not in availableEpochTicks:
                        missingEpoch = _ticks_to_datetime(currentTimeTicks)
                        missing_epochs.append(missingEpoch)
                        if missingList2 and missingEpoch == missingList2[-1][1] + timeSpan2:
                            missingList2[-1] = (missingList2[-1][0], missingEpoch)
                        else:
                            missingList2.append((missingEpoch, missingEpoch))
                    currentTimeTicks += stepTicks
                    expectedEpochIndex += 1

                resultLine2 = ""
                if len(missing_epochs) != 0:
                    MissingOutputLines.append("")
                    MissingOutputLines.append("File Name: " + Path(file).name)
                    resultLine2 = (
                        "Total : "
                        + str(len(missing_epochs))
                        + " Epochs : "
                        + self.PrintMissingIntervals(missingList2)
                    )
                    MissingOutputLines.append(resultLine2)

                totalDifferenceTicks = lastEpochTicks - firstEpochTicks
                totalObservationDuration = _format_timespan(totalDifferenceTicks)

                totalDifferenceInSeconds = (
                    totalDifferenceTicks / _TICKS_PER_SECOND
                    + observationInterval
                )
                requiredEpochsCount = totalDifferenceInSeconds / observationInterval
                availableEpochsRatio = round(
                    len(epochsAsTicks) / requiredEpochsCount * 100,
                    2,
                )

                self.UpdateProgress(index, 100)
                self.UpdateStatus(
                    index,
                    "Finished",
                    f"{availableEpochsRatio:.2f}",
                    totalObservationDuration,
                )

            AvailabilityOutputLines.append("")
            AvailabilityOutputLines.append(
                "File Name: "
                + Path(file).name
                + " Epoch Availability(%): "
                + f"{availableEpochsRatio:.2f}"
                + " Duration: "
                + totalObservationDuration
            )
            AvailabilityOutputLines.append("REC: " + rectype)
            AvailabilityOutputLines.append("ANT: " + anttype)

            if self._CutoffEnabled():
                AvailabilityOutputLines.append(
                    "Cut-Off (deg): " + str(self._CutoffInput())
                )

            if self._EpochsFrequenciesChecked():
                self._ThrowIfCancellationRequested()
                correspondingBlocks: dict[str, str | None] = {}

                for constellation in TotalFrequencies.values():
                    for frequency in constellation.values():
                        for satID in frequency:
                            correspondingBlock = atxProcessor.GetCorrespondingBlock(
                                self._AtxDateRanges(),
                                firstEpoch,
                                satID,
                            )
                            if satID not in correspondingBlocks:
                                correspondingBlocks[satID] = correspondingBlock

                for userSelectedSystemID in self.userSelectedSys1:
                    self._ThrowIfCancellationRequested()
                    selectedConstellationKey = (
                        userSelectedSystemID
                        if userSelectedSystemID in CountedFrequencies
                        else userSelectedSystemID[0:1]
                    )

                    if selectedConstellationKey in CountedFrequencies:
                        AvailabilityOutputLines.append(
                            f"+++{userSelectedSystemID}+++"
                        )
                        CountedfrequencyDictionary = CountedFrequencies[
                            selectedConstellationKey
                        ]

                        allSatellitesCounted: set[str] = set()
                        if selectedConstellationKey == "C3":
                            allSatellitesCounted.update(limited3gPrns)

                        for frequencyKeys in CountedfrequencyDictionary.values():
                            for SatellitesKeys in frequencyKeys:
                                allSatellitesCounted.add(str(SatellitesKeys))

                        sortedAllSatellitesCounted = sorted(allSatellitesCounted)
                        spaceBetweenElements = "     "
                        joinedString = spaceBetweenElements.join(
                            sortedAllSatellitesCounted
                        )
                        formattedString = (
                            "       Average     "
                            + joinedString
                            + spaceBetweenElements
                        )
                        AvailabilityOutputLines.append(formattedString)

                        J01_2023 = {
                            "J_C1Z", "J_L1Z", "J_D1Z", "J_S1Z",
                            "J_C6S", "J_L6S", "J_D6S", "J_S6S",
                            "J_C6L", "J_L6L", "J_D6L", "J_S6L",
                            "J_C6X", "J_L6X", "J_D6X", "J_S6X",
                        }
                        J02_03_07_2022 = {
                            "J_C1Z", "J_L1Z", "J_D1Z", "J_S1Z"
                        }

                        for frequencyKeys in CountedfrequencyDictionary:
                            writtenResultsFrequencies: list[str] = []
                            fline = ""
                            CountedsatellitesDictionary = CountedfrequencyDictionary[
                                frequencyKeys
                            ]
                            observationCode = self.GetObservationCodeFromFrequencyKey(
                                frequencyKeys
                            )

                            for satelliteInDictionaryCounted in sortedAllSatellitesCounted:
                                constellationInDic = selectedConstellationKey

                                has_counted_value = (
                                    satelliteInDictionaryCounted
                                    in CountedsatellitesDictionary
                                )
                                has_total = (
                                    constellationInDic in TotalFrequencies
                                    and frequencyKeys
                                    in TotalFrequencies[constellationInDic]
                                    and satelliteInDictionaryCounted
                                    in TotalFrequencies[constellationInDic][frequencyKeys]
                                )

                                if (
                                    satelliteInDictionaryCounted in limited3gPrns
                                    and frequencyKeys in unsupported3g
                                    and not has_total
                                ):
                                    fline += "N/A".rjust(8)
                                    continue

                                if has_counted_value and has_total:
                                    value = CountedsatellitesDictionary[
                                        satelliteInDictionaryCounted
                                    ]
                                    totalEpochsInFrequency = TotalFrequencies[
                                        constellationInDic
                                    ][frequencyKeys][satelliteInDictionaryCounted]

                                    if totalEpochsInFrequency != 0:
                                        if constellationInDic in ("G", "R"):
                                            try:
                                                block = correspondingBlocks[
                                                    satelliteInDictionaryCounted
                                                ]

                                                if (
                                                    not _contains_key_csharp(
                                                        self.blockSpecificFrequencies,
                                                        block,
                                                    )
                                                    and observationCode
                                                    in self.allSpecificFrequenciesyConstellation[
                                                        constellationInDic
                                                    ]
                                                ):
                                                    fline += "N/A".rjust(8)
                                                else:
                                                    percentage = round(
                                                        value
                                                        * 100.0
                                                        / totalEpochsInFrequency,
                                                        2,
                                                    )
                                                    fwrite = f"{percentage:.2f}"
                                                    fline += fwrite.rjust(8)
                                                    writtenResultsFrequencies.append(fwrite)
                                            except Exception:
                                                fline += "ER_ATX".rjust(8)

                                        elif constellationInDic == "J":
                                            if (
                                                satelliteInDictionaryCounted != "J01"
                                                and firstEpoch < qzss_defined_1
                                            ):
                                                if frequencyKeys in J01_2023:
                                                    fline += "N/A".rjust(8)
                                                else:
                                                    percentage = round(
                                                        value
                                                        * 100.0
                                                        / totalEpochsInFrequency,
                                                        2,
                                                    )
                                                    fwrite = f"{percentage:.2f}"
                                                    fline += fwrite.rjust(8)
                                                    writtenResultsFrequencies.append(fwrite)
                                            elif (
                                                satelliteInDictionaryCounted == "J04"
                                                and firstEpoch < qzss_defined_2
                                            ):
                                                if frequencyKeys in J02_03_07_2022:
                                                    fline += "N/A".rjust(8)
                                                else:
                                                    percentage = round(
                                                        value
                                                        * 100.0
                                                        / totalEpochsInFrequency,
                                                        2,
                                                    )
                                                    fwrite = f"{percentage:.2f}"
                                                    fline += fwrite.rjust(8)
                                                    writtenResultsFrequencies.append(fwrite)
                                            else:
                                                percentage = round(
                                                    value
                                                    * 100.0
                                                    / totalEpochsInFrequency,
                                                    2,
                                                )
                                                fwrite = f"{percentage:.2f}"
                                                fline += fwrite.rjust(8)
                                                writtenResultsFrequencies.append(fwrite)
                                        else:
                                            percentage = round(
                                                value
                                                * 100.0
                                                / totalEpochsInFrequency,
                                                2,
                                            )
                                            fwrite = f"{percentage:.2f}"
                                            fline += fwrite.rjust(8)
                                            writtenResultsFrequencies.append(fwrite)

                                    else:
                                        block = correspondingBlocks[
                                            satelliteInDictionaryCounted
                                        ]

                                        if block is not None:
                                            if block in self.blockSpecificFrequencies:
                                                if (
                                                    observationCode
                                                    in self.blockSpecificFrequencies[block]
                                                ):
                                                    fline += "0.00".rjust(8)
                                                    writtenResultsFrequencies.append("0.00")
                                                else:
                                                    fline += "N/A".rjust(8)
                                            else:
                                                fline += "0.00".rjust(8)
                                                writtenResultsFrequencies.append("0.00")
                                        else:
                                            fline += "ER_ATX".rjust(8)

                                else:
                                    if constellationInDic in ("G", "R"):
                                        block = correspondingBlocks[
                                            satelliteInDictionaryCounted
                                        ]

                                        if block is not None:
                                            if block in self.blockSpecificFrequencies:
                                                if (
                                                    observationCode
                                                    in self.blockSpecificFrequencies[block]
                                                ):
                                                    fline += "0.00".rjust(8)
                                                    writtenResultsFrequencies.append("0.00")
                                                else:
                                                    if (
                                                        observationCode
                                                        not in (
                                                            self
                                                            .allSpecificFrequenciesyConstellation[
                                                                constellationInDic
                                                            ]
                                                        )
                                                    ):
                                                        fline += "0.00".rjust(8)
                                                        writtenResultsFrequencies.append("0.00")
                                                    else:
                                                        fline += "N/A".rjust(8)
                                            else:
                                                if (
                                                    observationCode
                                                    in self.allSpecificFrequenciesyConstellation[
                                                        constellationInDic
                                                    ]
                                                ):
                                                    fline += "N/A".rjust(8)
                                                else:
                                                    fline += "0.00".rjust(8)
                                                    writtenResultsFrequencies.append("0.00")
                                        else:
                                            fline += "ER_ATX".rjust(8)

                                    elif constellationInDic == "J":
                                        if (
                                            satelliteInDictionaryCounted != "J01"
                                            and firstEpoch < qzss_defined_1
                                        ):
                                            if frequencyKeys in J01_2023:
                                                fline += "N/A".rjust(8)
                                            else:
                                                fline += "0.00".rjust(8)
                                                writtenResultsFrequencies.append("0.00")
                                        elif (
                                            satelliteInDictionaryCounted == "J04"
                                            and firstEpoch < qzss_defined_2
                                        ):
                                            if frequencyKeys in J02_03_07_2022:
                                                fline += "N/A".rjust(8)
                                            else:
                                                fline += "0.00".rjust(8)
                                                writtenResultsFrequencies.append("0.00")
                                        else:
                                            fline += "0.00".rjust(8)
                                            writtenResultsFrequencies.append("0.00")

                                    else:
                                        fline += "0.00".rjust(8)
                                        writtenResultsFrequencies.append("0.00")

                            averageString = ""
                            if writtenResultsFrequencies:
                                validDoubles: list[float] = []

                                for value in writtenResultsFrequencies:
                                    try:
                                        validDoubles.append(float(value))
                                    except ValueError:
                                        pass

                                if validDoubles:
                                    average = sum(validDoubles) / len(validDoubles)
                                    averageString = f"{average:.2f}"

                            AvailabilityOutputLines.append(
                                f"{frequencyKeys:<6}{averageString:>8}{fline}".rstrip()
                            )

                        AvailabilityOutputLines.append(
                            f"---{userSelectedSystemID}---"
                        )
                        AvailabilityOutputLines.append("")

        if compressedFile:
            os.remove(rinexFile)

        return AvailabilityOutputLines, MissingOutputLines

    def _AtxDateRanges(self) -> list:
        dateRanges = getattr(
            self,
            "atx_date_ranges",
            None,
        )

        if dateRanges is None:
            return gVar.dateRanges

        return dateRanges

    @staticmethod
    def NormalizeRinex3SatelliteId(satelliteToken: str) -> str:
        if satelliteToken is None or not satelliteToken.strip():
            return satelliteToken

        trimmedSatellite = satelliteToken.strip()

        if len(trimmedSatellite) < 2:
            return trimmedSatellite

        system = trimmedSatellite[0]
        numberPart = trimmedSatellite[1:].strip()

        try:
            prnNumber = int(numberPart)
            return f"{system}{prnNumber:02d}"
        except ValueError:
            return trimmedSatellite

    @staticmethod
    def ResolveRinex3ConstellationId(
        constellationID: str,
        epochDate: datetime,
        satelliteID: str,
        dateRanges=None,
    ) -> str:
        if constellationID != "C":
            return constellationID

        activeDateRanges = (
            gVar.dateRanges
            if dateRanges is None
            else dateRanges
        )

        beidouBlock = (
            None
            if activeDateRanges is None
            else atxProcessor.GetCorrespondingBlock(
                activeDateRanges,
                epochDate,
                satelliteID,
            )
        )

        if beidouBlock is not None and beidouBlock.strip():
            if "BEIDOU-2" in beidouBlock.upper():
                return "C2"

            if "BEIDOU-3" in beidouBlock.upper():
                return "C3"

        return constellationID

    @staticmethod
    def GetRinex3HeaderConstellationIds(systemId: str) -> list[str]:
        if systemId == "C":
            return ["C", "C2", "C3"]

        return [systemId]

    @staticmethod
    def GetObservationCodeFromFrequencyKey(frequencyKey: str) -> str:
        separatorIndex = frequencyKey.find("_")

        if separatorIndex >= 0 and separatorIndex + 1 < len(frequencyKey):
            return frequencyKey[separatorIndex + 1 :]

        return frequencyKey[2:5] if len(frequencyKey) >= 5 else frequencyKey

    @staticmethod
    def parseObservationFrequenciesFromRinex3Header(
        dataLines: list[str],
    ) -> dict[str, dict[str, dict[str, int]]]:
        headerOBSFRQDict: dict[str, dict[str, dict[str, int]]] = {}
        i = 0

        while i < len(dataLines):
            systemId = _substring(dataLines[i], 0, 1)
            systemIds = FrequencyAvailabilityRinex3Mixin.GetRinex3HeaderConstellationIds(
                systemId
            )

            for headerSystemId in systemIds:
                if headerSystemId not in headerOBSFRQDict:
                    headerOBSFRQDict[headerSystemId] = {}

            codeCount = int(_substring(dataLines[i], 1, 5))
            linesToProcess = math.ceil(codeCount / 13)
            startOffset = 6

            for line in range(linesToProcess):
                endOffset = startOffset + 4 * min(
                    13,
                    codeCount - line * 13,
                )

                for offset in range(startOffset, endOffset, 4):
                    obsType = _substring(
                        dataLines[i + line],
                        offset,
                        4,
                    ).strip()

                    if obsType:
                        for headerSystemId in systemIds:
                            code = headerSystemId + "_" + obsType

                            if code not in headerOBSFRQDict[headerSystemId]:
                                headerOBSFRQDict[headerSystemId][code] = {}

            i += linesToProcess

        return headerOBSFRQDict

    @staticmethod
    def parseObservationFrequenciesMissing(
        dataLines: list[str],
    ) -> dict[str, dict[str, dict[str, list[datetime]]]]:
        tempOBSDict: dict[str, dict[str, dict[str, list[datetime]]]] = {}
        i = 0

        while i < len(dataLines):
            systemId = _substring(dataLines[i], 0, 1)
            systemIds = FrequencyAvailabilityRinex3Mixin.GetRinex3HeaderConstellationIds(
                systemId
            )

            for headerSystemId in systemIds:
                if headerSystemId not in tempOBSDict:
                    tempOBSDict[headerSystemId] = {}

            codeCount = int(_substring(dataLines[i], 1, 5))
            linesToProcess = math.ceil(codeCount / 13)
            startOffset = 6

            for line in range(linesToProcess):
                endOffset = startOffset + 4 * min(
                    13,
                    codeCount - line * 13,
                )

                for offset in range(startOffset, endOffset, 4):
                    obsType = _substring(
                        dataLines[i + line],
                        offset,
                        4,
                    ).strip()

                    if obsType:
                        for headerSystemId in systemIds:
                            code = headerSystemId + "_" + obsType

                            if code not in tempOBSDict[headerSystemId]:
                                tempOBSDict[headerSystemId][code] = {}

            i += linesToProcess

        return tempOBSDict

    @staticmethod
    def parseObservationFrequencies2dataSet(
        dataLines: list[str],
    ) -> dict[str, list[str]]:
        consellationFrequencies: dict[str, list[str]] = {}
        i = 0

        while i < len(dataLines):
            consellationId = _substring(dataLines[i], 0, 1)
            constellationIds = FrequencyAvailabilityRinex3Mixin.GetRinex3HeaderConstellationIds(
                consellationId
            )

            for headerConstellationId in constellationIds:
                if headerConstellationId not in consellationFrequencies:
                    consellationFrequencies[headerConstellationId] = []

            frequencyCount = int(_substring(dataLines[i], 1, 5))
            linesToProcess = math.ceil(frequencyCount / 13)
            startOffset = 6

            for line in range(linesToProcess):
                what = startOffset + 4 * min(  # noqa: F841
                    13,
                    frequencyCount - line * 13,
                )

                endOffset = startOffset + 4 * min(
                    13,
                    frequencyCount - line * 13,
                )

                for offset in range(startOffset, endOffset, 4):
                    obsType = _substring(
                        dataLines[i + line],
                        offset,
                        4,
                    ).strip()

                    if obsType:
                        for headerConstellationId in constellationIds:
                            frequency = headerConstellationId + "_" + obsType

                            if (
                                frequency
                                not in consellationFrequencies[headerConstellationId]
                            ):
                                consellationFrequencies[headerConstellationId].append(
                                    frequency
                                )

            i += linesToProcess

        return consellationFrequencies
