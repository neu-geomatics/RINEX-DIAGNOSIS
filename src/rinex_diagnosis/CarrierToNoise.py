import asyncio
import functools
import io
import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from rinex_diagnosis.atxProcessor import atxProcessor
from rinex_diagnosis.BasicHandler import (
    ProcessingCanceled,
    get_special_event_record_count,
)
from rinex_diagnosis.calculateCutOff import calculateCutOff
from rinex_diagnosis.gVar import gVar
from rinex_diagnosis.OrbFileMapper import OrbFileMapper
from rinex_diagnosis.ParseEpochLine import RinexUtils
from rinex_diagnosis.readHeader import readHeader
from rinex_diagnosis.RinexNavParser import RinexNavParser


@dataclass
class SNRRecord:
    Constellation: str
    Satellite: str
    Time: str
    satcutoff: float
    Values: dict[str, float]


class CarrierToNoise:
    ConstellationOrder = ["G", "R", "E", "C2", "C3", "J", "I"]

    @staticmethod
    def _get_rinex_base_name(filePath: str) -> str:
        return Path(filePath).stem

    @staticmethod
    def _throw_if_canceled(cancel_event) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise ProcessingCanceled()

    @staticmethod
    def _progress_reporter(progress, total, first, last):
        """Map positions 0..total onto first..last percent; report rising values only."""
        if progress is None:
            return None
        total = max(total, 1)
        reported = first - 1

        def report(position):
            nonlocal reported
            percent = first + min(position, total) * (last - first) // total
            if percent > reported:
                reported = percent
                progress(percent)

        return report

    @staticmethod
    def _parse_share(exportFormat: str, cutoff: bool) -> int:
        """Percentage reserved for reading the RINEX before the export starts.

        Measured on a daily 30 s file: the TXT export is short, whereas the
        XLSX export takes about twice the reading time without cut-off and
        about half of it with the orbit/elevation computations of a cut-off.
        """
        if exportFormat == "txt":
            return 90
        if exportFormat == "excel":
            return 60 if cutoff else 30
        return 99

    @staticmethod
    def _active_date_ranges(dateRanges):
        return gVar.dateRanges if dateRanges is None else dateRanges

    @staticmethod
    def _normalize_prn(dataLine: str) -> str:
        rawPrn = dataLine[0:3]
        system = rawPrn[0]
        numberPart = rawPrn[1:].strip()
        return f"{system}{int(numberPart):02d}"

    @staticmethod
    def _normalize_sat_type(
        rawSatType: str,
        prn: str,
        epochDate: datetime,
        dateRanges,
    ) -> tuple[str | None, str | None]:
        if rawSatType != "C":
            return rawSatType, None

        beidouBlock = atxProcessor.GetCorrespondingBlock(
            dateRanges,
            epochDate,
            prn,
        )

        if beidouBlock is None:
            return None, None

        if "BEIDOU-2" in beidouBlock:
            return "C2", beidouBlock

        if "BEIDOU-3" in beidouBlock:
            return "C3", beidouBlock

        return None, beidouBlock

    @staticmethod
    def _find_closest_ephemeris(candidates, targetEpoch: datetime):
        closest = None
        closestSeconds = None

        for candidate in candidates:
            differenceSeconds = abs(
                (candidate.Epoch - targetEpoch).total_seconds()
            )

            if closestSeconds is None or differenceSeconds < closestSeconds:
                closest = candidate
                closestSeconds = differenceSeconds

        return closest

    @staticmethod
    def _read_file_and_header(
        filePath: str,
        cancel_event=None,
    ) -> tuple[
        list[str],
        int,
        dict[str, list[str]],
        dict[str, list[str]],
        tuple[float, float, float],
    ]:
        CarrierToNoise._throw_if_canceled(cancel_event)

        with open(filePath, "r", encoding="utf-8-sig") as file:
            rinexFileContent = file.read().splitlines()

        CarrierToNoise._throw_if_canceled(cancel_event)

        obsTypesHeaderLines: list[str] = []
        EOFindex = 0
        receiverX = 0.0
        receiverY = 0.0
        receiverZ = 0.0

        for countEOF, line in enumerate(rinexFileContent, start=1):
            if "END OF HEADER" in line:
                EOFindex = countEOF
                break

            if "SYS / # / OBS TYPES" in line:
                obsTypesHeaderLines.append(line)

            if "APPROX POSITION XYZ" in line:
                parts = line.strip().split()
                if len(parts) >= 4:
                    receiverX = float(parts[0])
                    receiverY = float(parts[1])
                    receiverZ = float(parts[2])

            if (countEOF & 0xFF) == 0:
                CarrierToNoise._throw_if_canceled(cancel_event)

        headerOBStypes = readHeader.getObservationTypes(obsTypesHeaderLines)
        headerOBStypes.pop("S", None)

        headerOBStypesSNR: dict[str, list[str]] = {}
        for key in list(headerOBStypes.keys()):
            headerOBStypesSNR[key] = [
                value
                for value in headerOBStypes[key]
                if value.startswith(f"{key}_S")
            ]

        return (
            rinexFileContent,
            EOFindex,
            headerOBStypes,
            headerOBStypesSNR,
            (receiverX, receiverY, receiverZ),
        )

    @staticmethod
    def _parse_snr_values(
        dataLine: str,
        satType: str,
        headerOBStypes: dict[str, list[str]],
        headerOBStypesSNR: dict[str, list[str]],
    ) -> dict[str, float] | None:
        snrFreqs = headerOBStypesSNR.get(satType)
        if snrFreqs is None:
            return None

        # Receiver files with a comma decimal separator have been observed in
        # the same data family handled by the visibility frequency modes. Keep
        # the original RINEX untouched and normalize only the temporary line.
        obsData = RinexUtils.ParseDataLine(dataLine.replace(",", "."))
        if obsData is None:
            return None

        snrValues: dict[str, float] = {}

        for freq in snrFreqs:
            indexOfSNR = headerOBStypes[satType].index(freq)

            if 0 <= indexOfSNR < len(obsData[1]):
                snrValue = obsData[1][indexOfSNR][0]
                snrValues[freq] = round(snrValue, 1)
            else:
                snrValues[freq] = 0.0

        return snrValues

    @staticmethod
    def _iter_epoch_blocks(
        rinexFileContent: list[str],
        sindex: int,
        cancel_event=None,
        progress=None,
        progress_end: int = 99,
    ):
        i = sindex
        report = CarrierToNoise._progress_reporter(
            progress, len(rinexFileContent) - sindex, 0, progress_end,
        )

        while i < len(rinexFileContent):
            CarrierToNoise._throw_if_canceled(cancel_event)
            currentLine = rinexFileContent[i]

            if not currentLine.startswith(">"):
                i += 1
                continue

            if report is not None:
                report(i - sindex)

            specialRecordCount = get_special_event_record_count(currentLine)
            if specialRecordCount is not None:
                i += specialRecordCount + 1
                continue

            epochInfo = RinexUtils.ParseVisibilityEpoch(currentLine)
            if epochInfo is None:
                i += 1
                continue

            start = i + 1
            end = min(i + epochInfo.SatelliteCount + 1, len(rinexFileContent))
            yield epochInfo, rinexFileContent[start:end]
            i += epochInfo.SatelliteCount + 1

        if report is not None:
            report(len(rinexFileContent) - sindex)

    @staticmethod
    def _valid_satellite_line(dataLine: str) -> bool:
        if not dataLine.strip() or len(dataLine) < 3:
            return False

        payload = dataLine[3:] if len(dataLine) > 3 else ""
        return not any(character.isalpha() for character in payload)

    @staticmethod
    def _parse_without_cutoff(
        filePath: str,
        selectedSystems: list[str],
        cancel_event=None,
        dateRanges=None,
        *,
        progress=None,
        progress_end: int = 99,
    ) -> tuple[list[str], list[SNRRecord]]:
        result: list[str] = []
        snrData: list[SNRRecord] = []
        activeDateRanges = CarrierToNoise._active_date_ranges(dateRanges)

        try:
            (
                rinexFileContent,
                sindex,
                headerOBStypes,
                headerOBStypesSNR,
                _,
            ) = CarrierToNoise._read_file_and_header(
                filePath,
                cancel_event,
            )

            for epochInfo, satelliteLines in CarrierToNoise._iter_epoch_blocks(
                rinexFileContent,
                sindex,
                cancel_event,
                progress,
                progress_end,
            ):
                epochDate = epochInfo.EpochDate
                currentEpoch = epochInfo.Formatted

                for dataLine in satelliteLines:
                    CarrierToNoise._throw_if_canceled(cancel_event)

                    if not CarrierToNoise._valid_satellite_line(dataLine):
                        continue

                    prn = CarrierToNoise._normalize_prn(dataLine)
                    satType = dataLine[0:1]

                    if satType == "S":
                        continue

                    satType, _ = CarrierToNoise._normalize_sat_type(
                        satType,
                        prn,
                        epochDate,
                        activeDateRanges,
                    )

                    # The selected ANTEX file is authoritative for BDS
                    # generation. If no time-valid block exists, do not guess.
                    if satType is None:
                        continue

                    if selectedSystems and satType not in selectedSystems:
                        continue

                    snrValues = CarrierToNoise._parse_snr_values(
                        dataLine,
                        satType,
                        headerOBStypes,
                        headerOBStypesSNR,
                    )

                    if snrValues:
                        snrData.append(
                            SNRRecord(
                                Constellation=satType,
                                Satellite=prn,
                                Time=currentEpoch,
                                satcutoff=0.0,
                                Values=snrValues,
                            )
                        )

        except ProcessingCanceled:
            raise
        except Exception as ex:
            result.append("Error reading file: " + str(ex))

        return result, snrData

    @staticmethod
    def _load_navigation(
        filePath: str,
        rinexFileContent: list[str],
        cancel_event=None,
    ):
        firstEpoch = None

        for line in rinexFileContent:
            CarrierToNoise._throw_if_canceled(cancel_event)

            if not line.startswith(">"):
                continue

            if get_special_event_record_count(line) is not None:
                continue

            firstEpoch = RinexUtils.ParseVisibilityEpoch(line)
            if firstEpoch is not None:
                break

        if firstEpoch is None:
            return None, None, "Error: No epoch lines found in observation file."

        orbitfolder = Path(filePath).parent / "navdata"
        mapper = OrbFileMapper(str(orbitfolder))
        navDataFilePath = mapper.GetFileForDate(firstEpoch.EpochDate)

        if not navDataFilePath or not Path(navDataFilePath).is_file():
            return (
                None,
                None,
                "Error: Navigation data file not found for "
                + firstEpoch.EpochDate.strftime("%Y-%m-%d")
                + ".",
            )

        CarrierToNoise._throw_if_canceled(cancel_event)
        ephemerides = RinexNavParser.LoadEphemerides(navDataFilePath)
        CarrierToNoise._throw_if_canceled(cancel_event)
        glonassEphemerides = RinexNavParser.LoadGlonassEphemerides(
            navDataFilePath
        )

        ephemeridesByPrn: dict[str, list] = {}
        for eph in ephemerides:
            ephemeridesByPrn.setdefault(eph.PRN, []).append(eph)

        glonassByPrn: dict[str, list] = {}
        for eph in glonassEphemerides:
            glonassByPrn.setdefault(eph.PRN, []).append(eph)

        return ephemeridesByPrn, glonassByPrn, None

    @staticmethod
    def _parse_with_cutoff(
        filePath: str,
        selectedSystems: list[str],
        cutoff_input: int | None,
        cancel_event=None,
        dateRanges=None,
        filterSelectedSystemsEarly: bool = True,
        *,
        progress=None,
        progress_end: int = 99,
        epoch_span: list[datetime] | None = None,
    ) -> tuple[list[str], list[SNRRecord]]:
        """``epoch_span``, when given, receives [first, last] RINEX epoch.

        The span covers every observation epoch, including epochs where no
        satellite passes the cut-off, so plots can use the RINEX start/end.
        """
        result: list[str] = []
        snrData: list[SNRRecord] = []
        activeDateRanges = CarrierToNoise._active_date_ranges(dateRanges)

        (
            rinexFileContent,
            sindex,
            headerOBStypes,
            headerOBStypesSNR,
            receiverPosition,
        ) = CarrierToNoise._read_file_and_header(
            filePath,
            cancel_event,
        )

        (
            ephemeridesByPrn,
            glonassByPrn,
            navigationError,
        ) = CarrierToNoise._load_navigation(
            filePath,
            rinexFileContent,
            cancel_event,
        )

        if navigationError is not None:
            result.append(navigationError)
            return result, snrData

        receiverX, receiverY, receiverZ = receiverPosition

        for epochInfo, satelliteLines in CarrierToNoise._iter_epoch_blocks(
            rinexFileContent,
            sindex,
            cancel_event,
            progress,
            progress_end,
        ):
            epochDate = epochInfo.EpochDate
            currentEpoch = epochInfo.Formatted
            if epoch_span is not None:
                if epoch_span:
                    epoch_span[0] = min(epoch_span[0], epochDate)
                    epoch_span[1] = max(epoch_span[1], epochDate)
                else:
                    epoch_span[:] = [epochDate, epochDate]

            for dataLine in satelliteLines:
                CarrierToNoise._throw_if_canceled(cancel_event)

                if not CarrierToNoise._valid_satellite_line(dataLine):
                    continue

                prn = CarrierToNoise._normalize_prn(dataLine)
                rawSatType = dataLine[0:1]

                if rawSatType == "S":
                    continue

                satType, beidouBlock = CarrierToNoise._normalize_sat_type(
                    rawSatType,
                    prn,
                    epochDate,
                    activeDateRanges,
                )

                if satType is None:
                    continue

                if (
                    rawSatType == "C"
                    and RinexNavParser.GetBeiDouOrbitTypeFromBlock(beidouBlock)
                    is None
                ):
                    continue

                if (
                    filterSelectedSystemsEarly
                    and selectedSystems
                    and satType not in selectedSystems
                ):
                    continue

                satX = 0.0
                satY = 0.0
                satZ = 0.0

                if prn.startswith("R"):
                    eph = CarrierToNoise._find_closest_ephemeris(
                        glonassByPrn.get(prn, ()),
                        epochDate,
                    )
                    if eph is not None:
                        satX, satY, satZ = RinexNavParser.ComputeRECEF(
                            eph,
                            epochDate,
                        )
                else:
                    eph = CarrierToNoise._find_closest_ephemeris(
                        ephemeridesByPrn.get(prn, ()),
                        epochDate,
                    )
                    if eph is not None:
                        if prn.startswith("C"):
                            satX, satY, satZ = RinexNavParser.ComputeECEF(
                                eph,
                                epochDate,
                                beidouBlock,
                            )
                        else:
                            satX, satY, satZ = RinexNavParser.ComputeECEF(
                                eph,
                                epochDate,
                            )

                cutoff = calculateCutOff.calculate(
                    satX * 1000,
                    satY * 1000,
                    satZ * 1000,
                    receiverX,
                    receiverY,
                    receiverZ,
                    epochDate,
                    prn,
                )

                snrValues = CarrierToNoise._parse_snr_values(
                    dataLine,
                    satType,
                    headerOBStypes,
                    headerOBStypesSNR,
                )

                if snrValues and (cutoff_input is None or cutoff >= cutoff_input):
                    snrData.append(
                        SNRRecord(
                            Constellation=satType,
                            Satellite=prn,
                            Time=currentEpoch,
                            satcutoff=cutoff,
                            Values=snrValues,
                        )
                    )

        if not filterSelectedSystemsEarly and selectedSystems:
            snrData = [
                record
                for record in snrData
                if record.Constellation in selectedSystems
            ]

        return result, snrData

    @staticmethod
    async def Run(
        filePath: str,
        selectedSystems: list[str],
        exportFormat: str,
        cancel_event=None,
        dateRanges=None,
        *,
        progress=None,
    ) -> list[str]:
        """``progress`` optionally receives rising percentages up to 99."""
        share = CarrierToNoise._parse_share(exportFormat, cutoff=False)
        result, snrData = await asyncio.to_thread(
            functools.partial(
                CarrierToNoise._parse_without_cutoff,
                filePath,
                selectedSystems,
                cancel_event,
                dateRanges,
                progress=progress,
                progress_end=share,
            )
        )

        CarrierToNoise._throw_if_canceled(cancel_event)
        CarrierToNoise._export_if_available(
            filePath,
            snrData,
            exportFormat,
            cutoff=False,
            progress=progress,
            progress_start=share,
        )
        if progress is not None:
            progress(99)
        return result

    @staticmethod
    async def RunCutoff(
        filePath: str,
        selectedSystems: list[str],
        exportFormat: str,
        cutoff_input: int,
        cancel_event=None,
        dateRanges=None,
        *,
        progress=None,
    ) -> list[str]:
        """``progress`` optionally receives rising percentages up to 99."""
        share = CarrierToNoise._parse_share(exportFormat, cutoff=True)
        result, snrData = await asyncio.to_thread(
            functools.partial(
                CarrierToNoise._parse_with_cutoff,
                filePath,
                selectedSystems,
                cutoff_input,
                cancel_event,
                dateRanges,
                True,
                progress=progress,
                progress_end=share,
            )
        )

        CarrierToNoise._throw_if_canceled(cancel_event)
        CarrierToNoise._export_if_available(
            filePath,
            snrData,
            exportFormat,
            cutoff=True,
            progress=progress,
            progress_start=share,
        )
        if progress is not None:
            progress(99)
        return result

    @staticmethod
    async def RunCutoffPLOT(
        filePath: str,
        selectedSystems: list[str],
        exportFormat: str,
        cutoff_input: int | None,
        cancel_event=None,
        dateRanges=None,
        progress_callback=None,
    ) -> list[str]:
        # exportFormat is intentionally retained because it is part of the
        # original C# method signature, even though plot generation does not
        # use it.
        _ = exportFormat

        epochSpan: list[datetime] = []
        result, snrData = await asyncio.to_thread(
            CarrierToNoise._parse_with_cutoff,
            filePath,
            selectedSystems,
            cutoff_input,
            cancel_event,
            dateRanges,
            False,
            epoch_span=epochSpan,
        )

        CarrierToNoise._throw_if_canceled(cancel_event)

        if progress_callback is not None:
            progress_callback("preparing", 0, 0, "", "")

        systemOrder = ["G", "R", "E", "C2", "C3", "J", "I"]
        combinedSelectedSystemsString = "".join(
            system for system in systemOrder if system in selectedSystems
        )

        outputDir = Path(filePath).parent / "CNR_Output"
        outputDir.mkdir(parents=True, exist_ok=True)
        rinexBaseName = CarrierToNoise._get_rinex_base_name(filePath)
        if cutoff_input is None:
            pdfOutputPath = outputDir / (
                f"{rinexBaseName}_CNR_Plots_NoCutOff_"
                f"{combinedSelectedSystemsString}.pdf"
            )
        else:
            pdfOutputPath = outputDir / (
                f"{rinexBaseName}_CNR_Plots_CutOff_{cutoff_input}_"
                f"{combinedSelectedSystemsString}.pdf"
            )

        await asyncio.to_thread(
            CarrierToNoise.GenerateAllPlotsAsPdf,
            snrData,
            str(pdfOutputPath),
            cutoff_input,
            cancel_event,
            progress_callback,
            tuple(epochSpan) if epochSpan else None,
        )
        return result

    @staticmethod
    def _export_if_available(
        filePath: str,
        snrData: list[SNRRecord],
        exportFormat: str,
        cutoff: bool,
        *,
        progress=None,
        progress_start: int = 0,
    ) -> None:
        """Write the selected output; ``progress`` rises from progress_start to 99."""
        if not snrData:
            return

        outputDir = Path(filePath).parent / "CNR_Output"
        outputDir.mkdir(parents=True, exist_ok=True)

        suffix = "_CNR_Cutoff" if cutoff else "_CNR"
        baseName = Path(filePath).stem + suffix

        if exportFormat == "txt":
            CarrierToNoise.ExportToTxt(
                snrData,
                str(outputDir / f"{baseName}.txt"),
            )
            if progress is not None:
                # The detailed TXT is most of the export; the summary is short.
                progress(progress_start + (99 - progress_start) * 4 // 5)
            CarrierToNoise.ExportSummaryToTxt(
                snrData,
                str(outputDir / f"{Path(filePath).stem}.summary_CNR.txt"),
            )
        elif exportFormat == "excel":
            report = CarrierToNoise._progress_reporter(
                progress, 2 * len(snrData), progress_start, 99,
            )
            CarrierToNoise.ExportToExcel(
                snrData,
                str(outputDir),
                baseName,
                progress=report,
            )

    @staticmethod
    def ExportSummaryToTxt(
        snrData: list[SNRRecord],
        outputFile: str,
    ) -> None:
        """Pool valid samples over all satellites and epochs for each signal."""
        statistics: dict[str, dict[str, tuple[float, float, float, int]]] = {}
        for record in snrData:
            signals = statistics.setdefault(record.Constellation, {})
            for key, value in record.Values.items():
                minimum, maximum, total, count = signals.setdefault(
                    key, (math.inf, -math.inf, 0.0, 0),
                )
                # Blank/absent observation slots are represented by NaN or zero.
                if math.isfinite(value) and value != 0:
                    signals[key] = (
                        min(minimum, value), max(maximum, value), total + value, count + 1,
                    )

        constellationNames = {
            "G": "GPS", "R": "GLONASS", "E": "Galileo",
            "C2": "BeiDou-2", "C3": "BeiDou-3", "J": "QZSS", "I": "IRNSS",
        }
        constellationOrder = {
            key: index for index, key in enumerate(CarrierToNoise.ConstellationOrder)
        }
        with open(outputFile, "w", encoding="utf-8", newline="\n") as writer:
            for constellation in sorted(
                statistics, key=lambda key: constellationOrder.get(key, len(constellationOrder)),
            ):
                title = f"Constellation: {constellationNames.get(constellation, constellation)}"
                writer.write("=" * (len(title) + 6) + "\n")
                writer.write(f"|| {title} ||\n")
                writer.write("=" * (len(title) + 6) + "\n\n")
                signals = statistics[constellation]
                keys = sorted(signals)
                writer.write(" " * 12 + "".join(key.rjust(10) for key in keys) + "\n")
                for label, field in (("Minimum:", 0), ("Average:", 2), ("Maximum:", 1)):
                    writer.write(label.ljust(12))
                    for key in keys:
                        values = signals[key]
                        count = values[3]
                        if count:
                            value = values[field] / count if field == 2 else values[field]
                            text = f"{value:.1f}"
                        else:
                            text = "N/A"
                        writer.write(text.rjust(10))
                    writer.write("\n")
                writer.write("\n")

    @staticmethod
    def ExportToTxt(
        snrData: list[SNRRecord],
        outputFile: str,
    ) -> None:
        constellationNames = {
            "G": "GPS",
            "R": "GLONASS",
            "E": "Galileo",
            "C2": "BeiDou-2",
            "C3": "BeiDou-3",
            "J": "QZSS",
            "I": "IRNSS",
        }

        grouped: dict[str, list[SNRRecord]] = {}
        for record in snrData:
            grouped.setdefault(record.Constellation, []).append(record)

        def constellationSortKey(key: str):
            try:
                return CarrierToNoise.ConstellationOrder.index(key)
            except ValueError:
                return len(CarrierToNoise.ConstellationOrder)

        with open(outputFile, "w", encoding="utf-8", newline="\n") as writer:
            for constellationKey in sorted(grouped, key=constellationSortKey):
                constellationName = constellationNames.get(
                    constellationKey,
                    constellationKey,
                )
                title = f"Constellation: {constellationName}"
                writer.write("=" * (len(title) + 6) + "\n")
                writer.write(f"|| {title} ||\n")
                writer.write("=" * (len(title) + 6) + "\n")

                satellites: dict[str, list[SNRRecord]] = {}
                for record in grouped[constellationKey]:
                    satellites.setdefault(record.Satellite, []).append(record)

                def satelliteSortKey(satellite: str):
                    numberPart = satellite[1:].lstrip("0")
                    try:
                        return int(numberPart)
                    except ValueError:
                        return 2**31 - 1

                for satellite in sorted(satellites, key=satelliteSortKey):
                    satelliteGroup = satellites[satellite]
                    satLine = f"Satellite: {satellite}"
                    writer.write(satLine + "\n")
                    writer.write("-" * len(satLine) + "\n")

                    snrKeys = sorted(
                        {
                            key
                            for record in satelliteGroup
                            for key in record.Values
                        }
                    )

                    epochWidth = max(len(record.Time) for record in satelliteGroup) + 1
                    colWidth = 8
                    writer.write("Epoch".ljust(epochWidth))
                    for key in snrKeys:
                        writer.write(key.ljust(colWidth))
                    writer.write("\n")

                    for record in sorted(satelliteGroup, key=lambda item: item.Time):
                        writer.write(record.Time.ljust(epochWidth))
                        for key in snrKeys:
                            if key in record.Values:
                                value = record.Values[key]
                                if math.isnan(value):
                                    text = "NaN"
                                elif value == math.inf:
                                    text = "Infinity"
                                elif value == -math.inf:
                                    text = "-Infinity"
                                else:
                                    text = f"{value:.1f}"
                                writer.write(text.ljust(colWidth))
                            else:
                                writer.write("".ljust(colWidth))
                        writer.write("\n")

                    writer.write("\n")

    @staticmethod
    def ExportToExcel(
        snrData: list[SNRRecord],
        outputdir: str,
        baseName: str,
        *,
        progress=None,
    ) -> None:
        """``progress`` optionally receives the work done out of 2 x records:
        one unit per record when its satellite sheet is filled and one when its
        constellation workbook has been saved."""
        from openpyxl import Workbook

        grouped: dict[str, list[SNRRecord]] = {}
        for record in snrData:
            grouped.setdefault(record.Constellation, []).append(record)
        done = 0

        for constellationKey, constellationGroup in grouped.items():
            workbook = Workbook()
            summarySheet = workbook.active
            summarySheet.title = "Summary"

            satellites: dict[str, list[SNRRecord]] = {}
            for record in constellationGroup:
                satellites.setdefault(record.Satellite, []).append(record)

            sortedSatellites = sorted(
                satellites,
                key=lambda satellite: int(satellite[1:]),
            )

            allSnrKeys = sorted(
                {
                    key
                    for record in constellationGroup
                    for key in record.Values
                }
            )

            summarySheet.cell(1, 1, "Satellite")
            for index, snrKey in enumerate(allSnrKeys, start=2):
                summarySheet.cell(1, index, snrKey)

            summaryRow = 2
            for satellite in sortedSatellites:
                satelliteGroup = satellites[satellite]
                summarySheet.cell(summaryRow, 1, satellite)

                for column, snrKey in enumerate(allSnrKeys, start=2):
                    values = [
                        record.Values[snrKey]
                        for record in satelliteGroup
                        if snrKey in record.Values
                        and record.Values[snrKey] != 0
                    ]
                    average = sum(values) / len(values) if values else 0.0
                    if math.isnan(average) or math.isinf(average):
                        average = 0.0
                    summarySheet.cell(summaryRow, column, round(average, 1))

                summaryRow += 1

            for satellite in sortedSatellites:
                satelliteGroup = satellites[satellite]
                worksheet = workbook.create_sheet(satellite)
                snrKeys = sorted(
                    {
                        key
                        for record in satelliteGroup
                        for key in record.Values
                    }
                )

                worksheet.cell(1, 1, "Time")
                for index, snrKey in enumerate(snrKeys, start=2):
                    worksheet.cell(1, index, snrKey)

                row = 2
                for record in sorted(satelliteGroup, key=lambda item: item.Time):
                    worksheet.cell(row, 1, record.Time)
                    for column, snrKey in enumerate(snrKeys, start=2):
                        if snrKey in record.Values:
                            value = record.Values[snrKey]
                            if math.isnan(value) or math.isinf(value):
                                value = 0.0
                            worksheet.cell(row, column, value)
                    row += 1

                done += len(satelliteGroup)
                if progress is not None:
                    progress(done)

            # Preserve the original blank row before the constellation average.
            summarySheet.cell(summaryRow + 1, 1, "Average")
            for column, snrKey in enumerate(allSnrKeys, start=2):
                values = [
                    record.Values[snrKey]
                    for record in constellationGroup
                    if snrKey in record.Values
                    and not math.isnan(record.Values[snrKey])
                    and record.Values[snrKey] != 0
                ]
                average = sum(values) / len(values) if values else 0.0
                if math.isnan(average) or math.isinf(average):
                    average = 0.0
                summarySheet.cell(summaryRow + 1, column, round(average, 1))

            for worksheet in workbook.worksheets:
                for columnCells in worksheet.columns:
                    width = max(
                        len(str(cell.value)) if cell.value is not None else 0
                        for cell in columnCells
                    )
                    worksheet.column_dimensions[columnCells[0].column_letter].width = (
                        width + 2
                    )

            outputFilePath = Path(outputdir) / (
                f"{baseName}_{constellationKey}.xlsx"
            )
            workbook.save(outputFilePath)
            done += len(constellationGroup)
            if progress is not None:
                progress(done)

    @staticmethod
    def _plot_satellite_sort_key(satellite: str):
        if not satellite or not satellite.strip():
            return (2**31 - 1, 2**31 - 1, satellite or "")

        if satellite.upper().startswith("C2"):
            groupKey = "C2"
            prefixLength = 2
        elif satellite.upper().startswith("C3"):
            groupKey = "C3"
            prefixLength = 2
        else:
            groupKey = satellite[0:1].upper()
            prefixLength = 1

        try:
            order = CarrierToNoise.ConstellationOrder.index(groupKey)
        except ValueError:
            order = 2**31 - 1

        digits = ""
        for character in satellite[prefixLength:]:
            if not character.isdigit():
                break
            digits += character

        try:
            satelliteNumber = int(digits)
        except ValueError:
            satelliteNumber = 2**31 - 1

        return (order, satelliteNumber, satellite)

    @staticmethod
    def _split_plot_segments(data: list[dict]):
        segments: list[list[dict]] = []
        current: list[dict] = []
        previousTime = None

        for item in data:
            currentTime = item["Time"]
            if (
                previousTime is not None
                and (currentTime - previousTime).total_seconds() > 5 * 60
            ):
                if current:
                    segments.append(current)
                current = []

            current.append(item)
            previousTime = currentTime

        if current:
            segments.append(current)

        return segments

    @staticmethod
    def _elevation_axis_limits(elevations) -> tuple[float, float]:
        """Fixed 0-90 deg elevation scale shared by every C/N0 plot.

        Satellites tracked slightly below the geometric horizon (negative
        elevation, possible thanks to atmospheric refraction) extend the lower
        limit to the next multiple of 5 deg so those points stay visible.
        """
        finite = [value for value in elevations if math.isfinite(value)]
        lowest = min(finite, default=0.0)
        lower = 0.0 if lowest >= 0 else 5.0 * math.floor(lowest / 5.0)
        return lower, 90.0

    @staticmethod
    def _create_plot_png(data: list[dict], title: str, time_span=None) -> bytes:
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        from matplotlib.figure import Figure
        from matplotlib.ticker import MultipleLocator

        from rinex_diagnosis.plot_time_axis import X_AXIS_LABEL, rinex_time_axis

        if time_span is None:
            time_span = (data[0]["Time"], data[-1]["Time"])
        timeAxis = rinex_time_axis(*time_span)

        figure = Figure(figsize=(10, 6), dpi=100)
        FigureCanvasAgg(figure)
        snrAxis = figure.subplots()
        elevationAxis = snrAxis.twinx()

        for segment in CarrierToNoise._split_plot_segments(data):
            times = [item["Time"] for item in segment]
            snrValues = [item["SNR"] for item in segment]
            elevationValues = [item["Elev"] for item in segment]
            snrAxis.plot(times, snrValues, linewidth=1.0, color="blue")
            elevationAxis.plot(times, elevationValues, linewidth=1.0, color="red")

        snrAxis.set_title(
            title + "\n" + timeAxis.span_text,
            fontweight="bold",
            fontsize=16,
        )
        snrAxis.set_xlabel(X_AXIS_LABEL, fontsize=13, fontweight="bold")
        snrAxis.set_ylabel("CNR (dB-Hz)", fontsize=13, fontweight="bold")
        elevationAxis.set_ylabel("Elevation (deg)", fontsize=13, fontweight="bold")
        snrAxis.tick_params(axis="y", colors="blue", labelsize=12)
        snrAxis.tick_params(axis="x", labelsize=12)
        snrAxis.yaxis.label.set_color("blue")
        elevationAxis.tick_params(axis="y", colors="red", labelsize=12)
        elevationAxis.yaxis.label.set_color("red")
        snrAxis.yaxis.set_major_locator(MultipleLocator(2))
        snrAxis.yaxis.set_minor_locator(MultipleLocator(1))
        elevationAxis.set_ylim(
            *CarrierToNoise._elevation_axis_limits(
                item["Elev"] for item in data
            )
        )
        elevationAxis.yaxis.set_major_locator(MultipleLocator(10))
        elevationAxis.yaxis.set_minor_locator(MultipleLocator(5))
        snrAxis.grid(True, axis="y", linestyle="-", linewidth=0.5, alpha=0.45)
        snrAxis.grid(True, axis="x", linestyle=":", linewidth=0.5, alpha=0.45)
        timeAxis.apply(snrAxis)
        for label in (snrAxis.get_xticklabels() + snrAxis.get_yticklabels()
                      + elevationAxis.get_yticklabels()):
            label.set_fontweight("bold")
        figure.tight_layout()

        stream = io.BytesIO()
        figure.savefig(stream, format="png", dpi=100)
        figure.clear()
        return stream.getvalue()

    @staticmethod
    def GenerateAllPlotsAsPdf(
        snrData: list[SNRRecord],
        outputPath: str,
        cutoffValue: int | None = None,
        cancel_event=None,
        progress_callback=None,
        time_span: tuple[datetime, datetime] | None = None,
    ) -> None:
        """``time_span`` is the RINEX (first, last) epoch for every X axis.

        Without it the span of all records is used, which can be shorter than
        the RINEX when a cut-off removes its first or last epochs.
        """
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib.utils import ImageReader
        from reportlab.pdfgen import canvas

        plotData: list[dict] = []
        satellites = sorted({record.Satellite for record in snrData})

        for satellite in satellites:
            satelliteData = [
                record for record in snrData if record.Satellite == satellite
            ]
            snrTypes = sorted(
                {
                    key
                    for record in satelliteData
                    for key in record.Values
                }
            )

            for snrType in snrTypes:
                specificData = [
                    {
                        "Time": datetime.fromisoformat(record.Time),
                        "SNR": record.Values[snrType],
                        "Elev": record.satcutoff,
                    }
                    for record in satelliteData
                    if snrType in record.Values and record.Values[snrType] > 0
                ]
                specificData.sort(key=lambda item: item["Time"])

                if not specificData:
                    continue

                if cutoffValue is None:
                    title = f"PRN: {satellite}  {snrType}"
                else:
                    title = (
                        f"PRN: {satellite}  {snrType} "
                        f"CutOff: {cutoffValue}°"
                    )

                plotData.append(
                    {
                        "satellite": satellite,
                        "snrType": snrType,
                        "data": specificData,
                        "title": title,
                    }
                )

        plotData.sort(
            key=lambda item: CarrierToNoise._plot_satellite_sort_key(
                item["satellite"]
            )
        )

        if time_span is None and plotData:
            allTimes = [point["Time"] for item in plotData for point in item["data"]]
            time_span = (min(allTimes), max(allTimes))

        if progress_callback is not None:
            progress_callback("plots", 0, len(plotData), "", "")

        pageSize = landscape(A4)
        pdf = canvas.Canvas(outputPath, pagesize=pageSize)
        pageWidth, pageHeight = pageSize

        pdf.setFont("Helvetica-Bold", 18)
        pdf.drawString(36, pageHeight - 50, "SNR and Elevation Analysis Report")
        pdf.setFont("Helvetica", 12)
        pdf.drawString(
            36,
            pageHeight - 75,
            "Generated on: " + datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )
        pdf.drawString(36, pageHeight - 95, f"Total Plots: {len(plotData)}")
        pdf.drawString(36, pageHeight - 130, "Summary by Constellation:")

        summary: dict[str, list[dict]] = {}
        for item in plotData:
            snrType = item["snrType"]
            underscore = snrType.find("_")
            constellation = snrType[:underscore] if underscore > 0 else snrType
            if constellation in CarrierToNoise.ConstellationOrder:
                summary.setdefault(constellation, []).append(item)

        y = pageHeight - 150
        for constellation in CarrierToNoise.ConstellationOrder:
            items = summary.get(constellation)
            if not items:
                continue
            satelliteCount = len({item["satellite"] for item in items})
            pdf.drawString(
                44,
                y,
                f"{constellation}: {satelliteCount} satellites, "
                f"{len(items)} plots",
            )
            y -= 18

        pdf.showPage()

        for completed, item in enumerate(plotData, start=1):
            CarrierToNoise._throw_if_canceled(cancel_event)
            pngBytes = CarrierToNoise._create_plot_png(
                item["data"],
                item["title"],
                time_span,
            )

            image = ImageReader(io.BytesIO(pngBytes))
            maxWidth = pageWidth - 60
            maxHeight = pageHeight - 120
            imageWidth = maxWidth
            imageHeight = imageWidth * 0.6
            if imageHeight > maxHeight:
                imageHeight = maxHeight
                imageWidth = imageHeight / 0.6

            imageX = (pageWidth - imageWidth) / 2
            imageY = pageHeight - 40 - imageHeight
            pdf.drawImage(
                image,
                imageX,
                imageY,
                width=imageWidth,
                height=imageHeight,
                preserveAspectRatio=True,
                mask="auto",
            )

            dataPoints = len(item["data"])
            averageSnr = sum(point["SNR"] for point in item["data"]) / dataPoints
            averageElevation = (
                sum(point["Elev"] for point in item["data"]) / dataPoints
            )

            pdf.setFont("Helvetica-Bold", 13)
            pdf.drawString(
                36,
                30,
                f"Statistics: {dataPoints} epochs | Avg SNR: "
                f"{averageSnr:.2f} dB-Hz | Avg Elevation: "
                f"{averageElevation:.1f}°",
            )
            pdf.showPage()

            if progress_callback is not None:
                progress_callback(
                    "page", completed, len(plotData),
                    item["satellite"], item["snrType"],
                )

        if progress_callback is not None:
            progress_callback("saving", len(plotData), len(plotData), "", "")
        pdf.save()
