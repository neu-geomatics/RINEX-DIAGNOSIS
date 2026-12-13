import math
from datetime import datetime, timedelta

from rinex_diagnosis.EpochInfo import EpochInfo


class RinexUtils:
    MissingFlag = -1

    @staticmethod
    def ParseEpochLine(line: str) -> EpochInfo | None:
        return RinexUtils._parse_epoch_line(line, preserve_fraction=False)

    @staticmethod
    def ParseVisibilityEpoch(line: str) -> EpochInfo | None:
        return RinexUtils._parse_epoch_line(line, preserve_fraction=True)

    @staticmethod
    def _parse_epoch_line(line: str, *, preserve_fraction: bool) -> EpochInfo | None:
        if not line.startswith(">"):
            return None

        try:
            year = int(line[1:6])
            month = int(line[6:9])
            day = int(line[9:12])
            hour = int(line[12:15])
            minute = int(line[15:18])
            seconds = line[18:29].strip()
            fraction = ""
            if preserve_fraction:
                whole, _, fraction = seconds.partition(".")
                if fraction and not fraction.isdigit():
                    return None
                delta = timedelta(seconds=int(whole), microseconds=int(fraction[:6].ljust(6, "0")))
            else:
                delta = timedelta(seconds=round(float(seconds)))

            date = datetime(
                year,
                month,
                day,
                hour,
                minute,
                0,
            )
            date = date + delta

            epochFlag = int(line[29:32])
            satelliteCount = int(line[32:35])

            return EpochInfo(
                EpochDate=date,
                EpochFlag=epochFlag,
                SatelliteCount=satelliteCount,
                fraction=fraction,
            )

        except Exception:
            return None

    @staticmethod
    def ParseOneCharFlag(ch: str) -> int:
        if not ch:
            return RinexUtils.MissingFlag

        c = ch[0]

        if c.isspace():
            return RinexUtils.MissingFlag

        if "0" <= c <= "9":
            return ord(c) - ord("0")

        return RinexUtils.MissingFlag

    @staticmethod
    def ParseDataLine(
        line: str,
    ) -> tuple[str, list[tuple[float, int, int]]] | None:
        if not line or line.isspace() or len(line) < 3:
            return None

        satelliteId = line[0:3].strip()
        data = line[3:]

        observations: list[tuple[float, int, int]] = []

        while data and not data.isspace():
            block = data[0:16] if len(data) >= 16 else data

            if len(block) >= 14:
                obsStr = block[0:14].strip()
            else:
                obsStr = block.strip()

            lliStr = block[14:15] if len(block) >= 15 else ""
            ssiStr = block[15:16] if len(block) >= 16 else ""

            if not obsStr or obsStr.isspace():
                obsValue = math.nan
            else:
                obsValue = float(obsStr)

            lli = RinexUtils.ParseOneCharFlag(lliStr)
            ssi = RinexUtils.ParseOneCharFlag(ssiStr)

            observations.append(
                (
                    obsValue,
                    lli,
                    ssi,
                )
            )

            data = data[16:] if len(data) > 16 else ""

        return satelliteId, observations
