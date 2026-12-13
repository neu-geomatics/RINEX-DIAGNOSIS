from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Generic, Iterator, MutableMapping, TypeVar

if TYPE_CHECKING:
    from rinex_diagnosis.atxProcessor import DateRange


K = TypeVar("K")
V = TypeVar("V")


class _OrdinalIgnoreCaseDict(MutableMapping[str, V], Generic[V]):
    def __init__(self, initial: dict[str, V]) -> None:
        self._store: dict[str, tuple[str, V]] = {}

        for key, value in initial.items():
            self[key] = value

    @staticmethod
    def _normalize(key: str) -> str:
        return key.casefold()

    def __getitem__(self, key: str) -> V:
        return self._store[self._normalize(key)][1]

    def __setitem__(self, key: str, value: V) -> None:
        self._store[self._normalize(key)] = (key, value)

    def __delitem__(self, key: str) -> None:
        del self._store[self._normalize(key)]

    def __iter__(self) -> Iterator[str]:
        for original_key, _ in self._store.values():
            yield original_key

    def __len__(self) -> int:
        return len(self._store)

    def get(
        self,
        key: str,
        default: V | None = None,
    ) -> V | None:
        item = self._store.get(self._normalize(key))

        if item is None:
            return default

        return item[1]


class _classproperty:
    def __init__(self, func):
        self.func = func

    def __get__(self, instance, owner):
        return self.func(owner)


class gVar:
    importedFilesPaths: list[str] = []
    allEpochStartsOfFiles: list = []
    userSelectedSystems: list[str] = []

    # Settings, ANTEX files and CDDIS credentials live in the main
    # RINEX DIAGNOSIS folder: src/rinex_diagnosis -> src -> project root.
    UserProgramFolder = str(
        Path(__file__).resolve().parents[2]
    )

    @_classproperty
    def UserAtxFolder(cls) -> str:
        return str(
            Path(cls.UserProgramFolder) / "atx"
        )

    @_classproperty
    def UserConfigFolder(cls) -> str:
        return str(
            Path(cls.UserProgramFolder) / "config"
        )

    @_classproperty
    def Crx2RnxPath(cls) -> str:
        # The converter bundled with the package for this operating system.
        from rinex_diagnosis.observation_import import crx2rnx_executable

        return str(crx2rnx_executable())

    @_classproperty
    def ProgramFolder(cls) -> str:
        return str(
            Path(__file__).resolve().parent
        )

    @_classproperty
    def ProgramDefaultsFolder(cls) -> str:
        return str(
            Path(cls.ProgramFolder) / "Defaults"
        )

    dateRanges: list[DateRange] = []

    ConstellationMap = _OrdinalIgnoreCaseDict(
        {
            "GPS": "G",
            "GLONASS": "R",
            "GALILEO": "E",
            "BDS2": "C2",
            "BDS3": "C3",
            "QZSS": "J",
            "IRNSS": "I",
        }
    )

    UseCustomThresholds = False

    ThresholdLc12_Le1s = 0.05
    ThresholdLc12_Le20s = 0.10
    ThresholdLc12_Le60s = 0.15
    ThresholdLc12_Le100s = 0.25
    ThresholdLc12_Gt100s = 0.35

    MwThreshold_Le1c = 1.0
    MwThreshold_Le20c = 1.5
    MwThreshold_Le60c = 2.0
    MwThreshold_Gt60c = 3.0

    @staticmethod
    def GetConstellationGroup(
        satId: str,
    ) -> str:
        sys = satId[0]

        if sys == "G":
            return "G"

        if sys == "R":
            return "R"

        if sys == "E":
            return "E"

        if sys == "J":
            return "J"

        if sys == "I":
            return "I"

        if sys == "C":
            return gVar.GetBeiDouGroupFromAtx(
                satId
            )

        return "UNK"

    @staticmethod
    def GetBeiDouGroupFromAtx(
        satId: str,
    ) -> str:
        if (
            satId is None
            or not satId.strip()
            or gVar.dateRanges is None
        ):
            return "C"

        for range_ in gVar.dateRanges:
            if (
                range_.SatellitePRN.casefold()
                != satId.casefold()
            ):
                continue

            if (
                "BEIDOU-2"
                in range_.SatBlock.upper()
            ):
                return "C2"

            if (
                "BEIDOU-3"
                in range_.SatBlock.upper()
            ):
                return "C3"

        return "C"

    @staticmethod
    def GetLc12Threshold(
        observationInterval: float,
    ) -> float:
        if not gVar.UseCustomThresholds:
            if observationInterval <= 1:
                return 0.05

            if observationInterval <= 20:
                return (
                    0.1
                    / 20.0
                    * observationInterval
                ) + 0.05

            if observationInterval <= 60:
                return 0.15

            if observationInterval <= 100:
                return 0.25

            return 0.35

        if observationInterval <= 1:
            return gVar.ThresholdLc12_Le1s

        if observationInterval <= 20:
            return gVar.ThresholdLc12_Le20s

        if observationInterval <= 60:
            return gVar.ThresholdLc12_Le60s

        if observationInterval <= 100:
            return gVar.ThresholdLc12_Le100s

        return gVar.ThresholdLc12_Gt100s

    @staticmethod
    def GetMwThreshold(
        rinexInterval: float,
        elevationDeg: float,
    ) -> float:
        if not gVar.UseCustomThresholds:
            if rinexInterval <= 1.0:
                baseThreshold = 1.0

            elif rinexInterval <= 20.0:
                baseThreshold = (
                    rinexInterval / 20.0
                ) + 1.0

            elif rinexInterval <= 60.0:
                baseThreshold = 2.0

            else:
                baseThreshold = 3.0

        else:
            if rinexInterval <= 1.0:
                baseThreshold = (
                    gVar.MwThreshold_Le1c
                )

            elif rinexInterval <= 20.0:
                baseThreshold = (
                    gVar.MwThreshold_Le20c
                )

            elif rinexInterval <= 60.0:
                baseThreshold = (
                    gVar.MwThreshold_Le60c
                )

            else:
                baseThreshold = (
                    gVar.MwThreshold_Gt60c
                )

        if elevationDeg <= 20.0:
            return (
                (-0.1 * elevationDeg) + 3.0
            ) * baseThreshold

        return baseThreshold
