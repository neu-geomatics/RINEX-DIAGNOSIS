from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import MutableMapping

from rinex_diagnosis.gui.tabs.frequency_availability_rinex3 import (
    FrequencyAvailabilityCancelled,
    FrequencyAvailabilityRinex3Mixin,
)
from rinex_diagnosis.gVar import gVar


@dataclass
class FrequencyAvailabilityProcessConfig:
    dateRanges: list
    blockSpecificFrequencies: dict[str, list[str]]
    allSpecificFrequenciesyConstellation: dict[str, set[str]]
    userSelectedSys1: list[str]
    epochsOnly: bool
    epochsFrequencies: bool
    cutoffEnabled: bool = False
    cutoffInput: int = 0


class FrequencyAvailabilityProcessWorker(
    FrequencyAvailabilityRinex3Mixin,
):
    def __init__(
        self,
        config: FrequencyAvailabilityProcessConfig,
        progressState: MutableMapping,
        statusState: MutableMapping,
        cancelEvent,
    ) -> None:
        gVar.dateRanges = config.dateRanges
        self.atx_date_ranges = list(
            config.dateRanges
        )

        self.blockSpecificFrequencies = config.blockSpecificFrequencies
        self.allSpecificFrequenciesyConstellation = (
            config.allSpecificFrequenciesyConstellation
        )
        self.userSelectedSys1 = config.userSelectedSys1

        self._processing_epochs_only = config.epochsOnly
        self._processing_epochs_frequencies = config.epochsFrequencies
        self._processing_cutoff_enabled = config.cutoffEnabled
        self._processing_cutoff_input = config.cutoffInput

        self._progressState = progressState
        self._statusState = statusState
        self._cancel_event = cancelEvent

    def UpdateProgress(
        self,
        itemIndex: int,
        progress: int,
    ) -> None:
        self._progressState[itemIndex] = progress

    def UpdateStatus(
        self,
        itemIndex: int,
        status: str,
        availability: str,
        duration: str,
    ) -> None:
        self._statusState[itemIndex] = (
            status,
            availability,
            duration,
        )

    @staticmethod
    def PrintMissingIntervals(
        missingIntervals: list[
            tuple[
                datetime,
                datetime,
            ]
        ],
    ) -> str:
        formattedIntervals: list[str] = []

        for interval in missingIntervals:
            start = interval[0]
            end = interval[1]

            startTime = start.strftime(
                "%H:%M:%S"
            )
            endTime = end.strftime(
                "%H:%M:%S"
            )

            if start == end:
                formattedIntervals.append(
                    startTime
                )
            else:
                formattedIntervals.append(
                    "from("
                    + startTime
                    + ") to("
                    + endTime
                    + ")"
                )

        return " ".join(
            formattedIntervals
        )


_PROCESS_WORKER: FrequencyAvailabilityProcessWorker | None = None


def initialize_frequency_availability_process_worker(
    config: FrequencyAvailabilityProcessConfig,
    progressState: MutableMapping,
    statusState: MutableMapping,
    cancelEvent,
) -> None:
    global _PROCESS_WORKER

    _PROCESS_WORKER = FrequencyAvailabilityProcessWorker(
        config,
        progressState,
        statusState,
        cancelEvent,
    )


def _get_rinex_version(
    filePath: str,
) -> float:
    try:
        with open(
            filePath,
            "r",
            encoding="utf-8-sig",
        ) as file:
            firstLine = file.readline().rstrip(
                "\r\n"
            )

        if (
            not firstLine.strip()
            or "RINEX VERSION / TYPE"
            not in firstLine
        ):
            return 0.0

        parts = firstLine.split()

        if len(parts) > 0:
            try:
                return float(parts[0])
            except ValueError:
                return 0.0

        return 0.0

    except Exception:
        return 0.0


def _has_null_characters(
    filePath: str,
) -> bool:
    try:
        with open(
            filePath,
            "rb",
        ) as file:
            while True:
                block = file.read(
                    1024 * 1024
                )

                if not block:
                    break

                if b"\x00" in block:
                    return True

        return False

    except Exception:
        return True


def process_frequency_availability_file_in_process(
    currentRNXFile: str,
    FileIndex: int,
) -> tuple[
    list[str] | None,
    list[str] | None,
]:
    if _PROCESS_WORKER is None:
        raise RuntimeError(
            "Frequency availability process worker "
            "was not initialized."
        )

    results: tuple[
        list[str] | None,
        list[str] | None,
    ] = (
        [],
        [],
    )

    rinexVersion = _get_rinex_version(
        currentRNXFile
    )

    if 3.0 <= rinexVersion < 5.0:
        try:
            if _has_null_characters(
                currentRNXFile
            ):
                _PROCESS_WORKER.UpdateStatus(
                    FileIndex,
                    "File Error",
                    "",
                    "",
                )
            else:
                results = (
                    _PROCESS_WORKER
                    .ProcessRinex3(
                        currentRNXFile,
                        FileIndex,
                    )
                )

        except FrequencyAvailabilityCancelled:
            _PROCESS_WORKER.UpdateStatus(
                FileIndex,
                "Canceled",
                "",
                "",
            )
            return [], []

        except Exception:
            _PROCESS_WORKER.UpdateStatus(
                FileIndex,
                "File Error",
                "",
                "",
            )

    return results
