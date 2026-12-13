from datetime import datetime


class EpochInfo:
    def __init__(
        self,
        EpochDate: datetime,
        EpochFlag: int,
        SatelliteCount: int,
        fraction: str = "",
    ) -> None:
        self.EpochDate = EpochDate
        self.EpochFlag = EpochFlag
        self.SatelliteCount = SatelliteCount
        self._fraction = fraction.rstrip("0")

    @property
    def Formatted(self) -> str:
        whole = self.EpochDate.strftime("%Y-%m-%d %H:%M:%S")
        # RINEX can carry seven fractional digits, one more than datetime.
        return whole + "." + self._fraction if self._fraction else whole
