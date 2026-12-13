from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


@dataclass
class LliRow:
    Epoch: datetime
    SatId: str
    Lli: int
    ObsType: str
    Elevation: float | None = None


@dataclass
class TurboEditRow:
    Epoch: datetime
    SatId: str
    PhasePair: str
    Elevation: float | None = None
    IsGlonassCdma: bool = False


class CycleSlipReport:
    PrefOrder = ("G", "R", "E", "C2", "C3", "J", "I", "C")

    ConNameMap = {
        "G": "GPS",
        "R": "GLONASS",
        "E": "GALILEO",
        "C2": "BEIDOU-2",
        "C3": "BEIDOU-3",
        "C": "BEIDOU",
        "J": "QZSS",
        "I": "IRNSS/NAVIC",
        "S": "SBAS",
    }

    @staticmethod
    def ConName(conId: str) -> str:
        return CycleSlipReport.ConNameMap.get(conId, conId)

    @staticmethod
    def CutoffHeaderLines(cutoff_input: int | None) -> list[str]:
        """Header line for the elevation cut-off entered in the GUI.

        A blank Cut-Off field (None) means no elevation filtering, so no
        line is written. Any entered value, including 0, is reported.
        """
        if cutoff_input is None:
            return []
        return [f"## Cutoff: {cutoff_input} degree"]

    @staticmethod
    def Build(
        filePath: str,
        lliByConstellation: dict[str, list[LliRow]],
        userObsTypes: dict[str, list[str]] | None,
        cutoff_input: int | None = None,
        availablePhaseCounts: dict[str, dict[str, int]] | None = None,
    ) -> str:
        lines: list[str] = []

        lines.append("## Rinex Diagnosis Cycle Slip Output File")
        lines.append(
            "## Processed File : "
            + Path(filePath).name
            + " , LLI — Loss-of-Lock Indicator (phase-only)"
        )
        lines.extend(CycleSlipReport.CutoffHeaderLines(cutoff_input))
        lines.append("##")
        lines.append(
            "## LLI : Digits 0–7 form a 3-bit mask: "
            "b2 b1 b0 (000-111)"
        )
        lines.append("## 0 or blank: OK or not known")
        lines.append(
            "## Bit 0 set: Cycle slip possible "
            "(loss of lock between epochs)"
        )
        lines.append(
            "## Bit 1 set: Half-cycle ambiguity/slip possible "
            "(this epoch only)"
        )
        lines.append(
            "## Bit 2 set: BOC-tracking of an MBOC-modulated "
            "signal (may have higher noise)"
        )
        lines.append(
            "## Lxx (elevation angle) : carrier-phase observation "
            "type followed by satellite elevation angle in degrees"
        )
        lines.append(
            "## data format : YYYY-MM-DD HH:MM:SS[.ffffff] "
            "PNR lliValue obsType (elevation angle)"
        )

        lines.append(
            "## ratio = flagged LLI observations / "
            "available phase observations × 100"
        )
        lines.append("")

        keysInOrder: list[str] = []

        for key in CycleSlipReport.PrefOrder:
            if key in lliByConstellation:
                keysInOrder.append(key)

        for key in sorted(lliByConstellation):
            if key not in keysInOrder:
                keysInOrder.append(key)

        for conId in keysInOrder:
            constellationRows = lliByConstellation[conId]

            if not constellationRows:
                continue

            lines.append(
                "+"
                + CycleSlipReport.ConName(conId)
                + " SUMMARY+"
            )

            countsByObsType: dict[str, int] = {}

            for row in constellationRows:
                countsByObsType[row.ObsType] = (
                    countsByObsType.get(row.ObsType, 0) + 1
                )

            for obsType in sorted(countsByObsType):
                flaggedCount = countsByObsType[obsType]
                availableCount = 0

                if availablePhaseCounts is not None:
                    availableCount = availablePhaseCounts.get(
                        conId,
                        {},
                    ).get(obsType, 0)

                if availableCount > 0:
                    ratio = (
                        flaggedCount
                        / availableCount
                        * 100.0
                    )
                    ratioText = f"{ratio:.1f}%"
                else:
                    ratioText = "N/A"

                lines.append(
                    f"{conId}_{obsType}: {flaggedCount} "
                    f"(ratio: {ratioText})"
                )

            lines.append("")

        for conId in keysInOrder:
            constellationRows = lliByConstellation[conId]

            if not constellationRows:
                continue

            niceName = CycleSlipReport.ConName(conId)
            lines.append("+++" + niceName + "+++")

            sortedRows = sorted(
                constellationRows,
                key=lambda row: (
                    row.Epoch,
                    row.SatId,
                    row.ObsType,
                ),
            )

            for row in sortedRows:
                detailLine = (
                    row.Epoch.isoformat(sep=" ")
                    + f" {row.SatId} {row.Lli} {row.ObsType}"
                )

                if row.Elevation is not None:
                    detailLine += f" ({row.Elevation:.1f})"
                else:
                    # Preserve the LLI record if orbit/elevation cannot
                    # be resolved, but never silently omit the elevation
                    # field from the detailed output.
                    detailLine += " (N/A)"

                lines.append(detailLine)

            lines.append("---" + niceName + "---")

        return "\n".join(lines) + "\n"

    @staticmethod
    def BuildTurboEdit(
        filePath: str,
        rowsByConstellation: dict[str, list[TurboEditRow]],
        availablePairCounts: dict[str, int] | None = None,
        cutoff_input: int | None = None,
    ) -> str:
        lines: list[str] = []

        lines.append("## Rinex Diagnosis Cycle Slip Output File")
        lines.append(
            "## Processed File : "
            + Path(filePath).name
            + " , TurboEdit (LFBMWA + MSTPIR)"
        )
        lines.extend(CycleSlipReport.CutoffHeaderLines(cutoff_input))
        lines.append("##")
        lines.append(
            "## Linear-fit forward and backward moving window averaging "
            "(LFBMWA) algorithm and a modified second-order time-difference "
            "phase Ionospheric residual (MSTPIR) algorithm based on "
            "TurboEdit method."
        )
        lines.append(
            "## The detector uses two code and two carrier-phase "
            "observations on two frequencies."
        )
        lines.append(
            "## The phase-pair label identifies the two carrier-phase "
            "observations used together for the detected event."
        )
        lines.append(
            "## flagValue 1 : a dual-frequency cycle-slip event was flagged."
        )
        lines.append(
            "## Elevation angle is given in degrees for every flagged event."
        )
        lines.append(
            "## * after a GLONASS PRN indicates that the configured "
            "phase pair for that event uses at least one GLONASS CDMA "
            "signal (G3, G1a or G2a)."
        )
        lines.append(
            "## data format : YYYY-MM-DD HH:MM:SS[.ffffff] PNR "
            "flagValue phasePair (elevation angle)"
        )
        lines.append(
            "## ratio = flagged cycle-slip events / "
            "available dual-frequency observation sets × 100"
        )
        lines.append("")

        keysInOrder: list[str] = []
        for key in CycleSlipReport.PrefOrder:
            if key in rowsByConstellation:
                keysInOrder.append(key)
        for key in sorted(rowsByConstellation):
            if key not in keysInOrder:
                keysInOrder.append(key)

        for conId in keysInOrder:
            rows = rowsByConstellation[conId]
            if not rows:
                continue

            lines.append(
                "+" + CycleSlipReport.ConName(conId) + " SUMMARY+"
            )

            countsByPair: dict[str, int] = {}
            for row in rows:
                countsByPair[row.PhasePair] = (
                    countsByPair.get(row.PhasePair, 0) + 1
                )

            available = 0
            if availablePairCounts is not None:
                available = availablePairCounts.get(conId, 0)

            for phasePair in sorted(countsByPair):
                flagged = countsByPair[phasePair]
                if available > 0:
                    ratio = flagged / available * 100.0
                    ratioText = f"{ratio:.1f}%"
                else:
                    ratioText = "N/A"

                lines.append(
                    f"{conId}_{phasePair}: {flagged} "
                    f"(ratio: {ratioText})"
                )

            lines.append("")

        for conId in keysInOrder:
            rows = rowsByConstellation[conId]
            if not rows:
                continue

            niceName = CycleSlipReport.ConName(conId)
            lines.append("+++" + niceName + "+++")

            for row in sorted(
                rows,
                key=lambda item: (
                    item.Epoch,
                    item.SatId,
                    item.PhasePair,
                ),
            ):
                satLabel = row.SatId
                if row.IsGlonassCdma and row.SatId.startswith("R"):
                    satLabel += "*"

                detailLine = (
                    row.Epoch.isoformat(sep=" ")
                    + f" {satLabel} 1 {row.PhasePair}"
                )

                if row.Elevation is None:
                    detailLine += " (N/A)"
                else:
                    detailLine += f" ({row.Elevation:.1f})"

                lines.append(detailLine)

            lines.append("---" + niceName + "---")

        return "\n".join(lines) + "\n"
