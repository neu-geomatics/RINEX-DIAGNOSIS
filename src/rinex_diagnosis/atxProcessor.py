import os
from datetime import datetime
from pathlib import Path

from rinex_diagnosis.gVar import gVar


class FormatException(ValueError):
    pass


def _substring(
    text: str,
    start: int,
    length: int,
) -> str:
    if start < 0 or length < 0:
        raise IndexError(
            "Substring indices are out of range."
        )

    if start + length > len(text):
        raise IndexError(
            "Substring extends beyond string length."
        )

    return text[start : start + length]


def _split_remove_empty(
    text: str,
    separator: str,
) -> list[str]:
    return [
        part
        for part in text.split(separator)
        if part != ""
    ]


def _parse_atx_datetime(
    value: str,
) -> datetime:
    date_part, fraction = value.rsplit(
        ".",
        1,
    )

    if len(fraction) != 7:
        raise ValueError(
            "ATX date must contain seven "
            "fractional-second digits."
        )

    base = datetime.strptime(
        date_part,
        "%Y-%m-%d-%H-%M-%S",
    )

    microseconds = int(fraction[:6])

    return base.replace(
        microsecond=microseconds
    )


class atxProcessor:
    @staticmethod
    def ReadRangesFromFormattedATX(
        filePath: str,
    ) -> list["DateRange"]:
        dateRanges: list[DateRange] = []

        if os.path.isfile(filePath):
            with open(
                filePath,
                "r",
                encoding="utf-8-sig",
            ) as reader:
                for line in reader:
                    line = line.rstrip("\r\n")

                    parts = line.split("&")

                    if len(parts) == 6:
                        satellitePRN = (
                            parts[2].strip()
                        )

                        startDate = (
                            _parse_atx_datetime(
                                parts[4].strip()
                            )
                        )

                        if parts[5].strip():
                            endDate = (
                                _parse_atx_datetime(
                                    parts[5].strip()
                                )
                            )
                        else:
                            endDate = datetime.max

                        whichBlock = (
                            parts[1].strip()
                        )

                        dateRanges.append(
                            DateRange(
                                startDate,
                                endDate,
                                whichBlock,
                                satellitePRN,
                            )
                        )

        else:
            print("File not found.")

        return dateRanges

    @staticmethod
    def BuildRangeIndex(
        dateRanges: (
            list["DateRange"]
            | dict[str, list["DateRange"]]
            | None
        ),
    ) -> dict[str, list["DateRange"]]:
        """Index ANTEX ranges by PRN while preserving source order.

        The order within each PRN bucket is intentionally unchanged so that
        overlapping/equal-date ranges resolve exactly as the original linear
        scan did.  Keys use casefold() to preserve case-insensitive lookup.
        """
        result: dict[str, list[DateRange]] = {}
        if not dateRanges:
            return result
        if isinstance(dateRanges, dict):
            return dateRanges

        for range_ in dateRanges:
            result.setdefault(
                range_.SatellitePRN.casefold(),
                [],
            ).append(range_)

        return result

    @staticmethod
    def GetCorrespondingBlock(
        dateRanges: (
            list["DateRange"]
            | dict[str, list["DateRange"]]
        ),
        date: datetime,
        satellitePRN: str,
    ) -> str | None:
        if isinstance(dateRanges, dict):
            candidates = dateRanges.get(
                satellitePRN.casefold(),
                (),
            )
        else:
            candidates = dateRanges

        for range_ in candidates:
            idendificationMark = _substring(
                range_.SatellitePRN,
                0,
                1,
            )

            if (
                range_.SatellitePRN.casefold()
                == satellitePRN.casefold()
                and range_.IsDateInRange(date)
            ):
                return (
                    idendificationMark
                    + "-"
                    + range_.SatBlock
                )

        return None

    def SpecificTypes(
        self,
    ) -> dict[str, list[str]]:
        satTypes2: dict[
            str,
            list[str],
        ] = {}

        filePath = os.path.join(
            gVar.UserConfigFolder,
            "BLOCK_TYPES_SPECIFIC_FREQUENCIES.txt",
        )

        with open(
            filePath,
            "r",
            encoding="utf-8-sig",
        ) as file:
            types = file.read().splitlines()

        for line in types:
            if "#" not in line:
                parts = _split_remove_empty(
                    line,
                    ":",
                )

                if len(parts) != 2:
                    raise FormatException(
                        "Line is not in correct format"
                    )

                key = parts[0].strip()

                values = [
                    part.strip()
                    for part in _split_remove_empty(
                        parts[1],
                        ",",
                    )
                ]

                satTypes2[key] = values

        return satTypes2

    def GetPRNBasedBlockDict(
        self,
        filepath: str,
    ) -> dict[str, list[str]]:
        atxfile = filepath

        print(
            "Read Started :" + atxfile
        )

        with open(
            atxfile,
            "r",
            encoding="utf-8-sig",
        ) as file:
            atxcontent = file.read().splitlines()

        PRNBasedBlockDict: dict[
            str,
            list[str],
        ] = {}

        lines: list[str] = []

        EoH = 0

        for i in range(len(atxcontent)):
            if "END OF HEADER" in atxcontent[i]:
                EoH = i
                break

        type_ = ""
        validFrom = ""
        validUntil = ""

        for i in range(
            EoH,
            len(atxcontent),
        ):
            line = atxcontent[i]

            if "TYPE / SERIAL NO" in line:
                block = _substring(
                    line,
                    0,
                    20,
                ).strip()

                PRN = _substring(
                    line,
                    20,
                    3,
                ).strip()

                SVN = _substring(
                    line,
                    41,
                    3,
                ).strip()

                if PRN in (
                    "R04",
                    "R05",
                    "R12",
                    "R21",
                ):
                    try:
                        checkSVN = int(SVN)
                        svnParsed = True
                    except ValueError:
                        svnParsed = False
                        checkSVN = 0

                    if (
                        svnParsed
                        and block == "GLONASS-M"
                    ):
                        if checkSVN > 755:
                            block = "GLONASS-M+"

                        type_ = (
                            block
                            + " & "
                            + PRN
                            + " & "
                            + SVN
                        )

                    else:
                        type_ = (
                            block
                            + " & "
                            + PRN
                            + " & "
                            + "Invalid SVN"
                        )

                else:
                    type_ = (
                        block
                        + " & "
                        + PRN
                        + " & "
                        + SVN
                    )

            elif "VALID FROM" in line:
                parts = _split_remove_empty(
                    line,
                    " ",
                )

                if len(parts) >= 6:
                    validFrom = (
                        parts[0]
                        + "-"
                        + parts[1]
                        + "-"
                        + parts[2]
                        + "-"
                        + parts[3]
                        + "-"
                        + parts[4]
                        + "-"
                        + parts[5]
                    )

            elif "VALID UNTIL" in line:
                parts = _split_remove_empty(
                    line,
                    " ",
                )

                if len(parts) >= 6:
                    validUntil = (
                        parts[0]
                        + "-"
                        + parts[1]
                        + "-"
                        + parts[2]
                        + "-"
                        + parts[3]
                        + "-"
                        + parts[4]
                        + "-"
                        + parts[5]
                    )

            if (
                i + 1 < len(atxcontent)
                and "SINEX CODE"
                in atxcontent[i + 1]
            ):
                if type_ and validFrom:
                    lines.append(
                        str(i)
                        + "&"
                        + type_
                        + " & "
                        + validFrom
                        + " & "
                        + validUntil
                    )

                    type_ = ""
                    validFrom = ""
                    validUntil = ""

            SatCheck = _substring(
                line,
                20,
                1,
            ).strip()

            if (
                "TYPE / SERIAL NO" in line
                and SatCheck
                not in (
                    "G",
                    "R",
                    "E",
                    "C",
                    "J",
                )
            ):
                print(
                    "Read until line:"
                    + str(i)
                )
                break

        for line in lines:
            parts = line.split("&")
            key = parts[2].strip()

            if key not in PRNBasedBlockDict:
                PRNBasedBlockDict[key] = []

            PRNBasedBlockDict[key].append(
                line
            )

        outputDirectory = os.path.dirname(
            atxfile
        )

        if not outputDirectory.strip():
            outputDirectory = (
                gVar.UserProgramFolder
            )

        formattedFileName = (
            "formatted_"
            + Path(
                atxfile
            ).stem
            + ".batx"
        )

        outputFile = os.path.join(
            outputDirectory,
            formattedFileName,
        )

        with open(
            outputFile,
            "w",
            encoding="utf-8",
            newline="\n",
        ) as file:
            for line in lines:
                file.write(line + "\n")

        return PRNBasedBlockDict

    @staticmethod
    def GetFormattedATXPath(
        filePath: str,
    ) -> str:
        atxPath = Path(filePath)

        return str(
            atxPath.with_name(
                "formatted_"
                + atxPath.stem
                + ".batx"
            )
        )

    def FormatAndReadATX(
        self,
        filePath: str,
    ) -> tuple[str, list["DateRange"]]:
        atxPath = Path(filePath)

        if not atxPath.is_file():
            raise FileNotFoundError(
                "ANTEX file not found: "
                + str(atxPath)
            )

        if atxPath.suffix.casefold() != ".atx":
            raise ValueError(
                "Selected file is not an ANTEX .atx file."
            )

        self.GetPRNBasedBlockDict(
            str(atxPath)
        )

        formattedPath = Path(
            self.GetFormattedATXPath(
                str(atxPath)
            )
        )

        if not formattedPath.is_file():
            raise RuntimeError(
                "Failed to create formatted ANTEX file: "
                + str(formattedPath)
            )

        dateRanges = (
            self.ReadRangesFromFormattedATX(
                str(formattedPath)
            )
        )

        if len(dateRanges) == 0:
            raise ValueError(
                "No satellite validity ranges were read from "
                "the selected ANTEX file."
            )

        return str(formattedPath), dateRanges


class DateRange:
    def __init__(
        self,
        startDate: datetime,
        endDate: datetime,
        satelliteBlock: str,
        satellitePRN: str,
    ) -> None:
        self.StartDate = startDate
        self.EndDate = endDate
        self.SatBlock = satelliteBlock
        self.SatellitePRN = satellitePRN

    def IsDateInRange(
        self,
        date: datetime,
    ) -> bool:
        return (
            date >= self.StartDate
            and date <= self.EndDate
        )
