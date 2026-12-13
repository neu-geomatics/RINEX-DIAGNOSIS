from datetime import datetime, timedelta
from pathlib import Path

from PySide6.QtGui import QColor
from PySide6.QtWidgets import QTableWidgetItem


class FrequencyAvailabilitySharedMixin:
    @staticmethod
    def HasNullCharacters(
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

        except Exception as ex:
            print(
                "Error reading currentRNXFile: "
                + str(ex)
            )

            return True

    @staticmethod
    def RemoveNullChars(
        filePath: str,
    ) -> bool:
        try:
            path = Path(
                filePath
            )

            with path.open(
                "rb",
            ) as file:
                allBytes = file.read()

            nonNullBytes = allBytes.replace(
                b"\x00",
                b"",
            )

            with path.open(
                "wb",
            ) as file:
                file.write(
                    nonNullBytes
                )

            return True

        except Exception as ex:
            print(
                "Error processing currentRNXFile: "
                + str(ex)
            )

            return False

    @staticmethod
    def GroupConsecutiveMissingEpochs(
        missingEpochs: list[datetime],
        interval: timedelta,
    ) -> list[
        tuple[
            datetime,
            datetime,
        ]
    ]:
        missingIntervals: list[
            tuple[
                datetime,
                datetime,
            ]
        ] = []

        if len(missingEpochs) == 0:
            return missingIntervals

        intervalStart = (
            missingEpochs[0]
        )

        intervalEnd = intervalStart

        for i in range(
            1,
            len(missingEpochs),
        ):
            if (
                missingEpochs[i]
                == intervalEnd
                + interval
            ):
                intervalEnd = (
                    missingEpochs[i]
                )

            else:
                if (
                    intervalStart
                    == intervalEnd
                ):
                    missingIntervals.append(
                        (
                            intervalStart,
                            intervalStart,
                        )
                    )

                else:
                    missingIntervals.append(
                        (
                            intervalStart,
                            intervalEnd,
                        )
                    )

                intervalStart = (
                    missingEpochs[i]
                )

                intervalEnd = (
                    intervalStart
                )

        if (
            intervalStart
            == intervalEnd
        ):
            missingIntervals.append(
                (
                    intervalStart,
                    intervalStart,
                )
            )

        else:
            missingIntervals.append(
                (
                    intervalStart,
                    intervalEnd,
                )
            )

        return missingIntervals

    @staticmethod
    def PrintMissingIntervals(
        missingIntervals: list[
            tuple[
                datetime,
                datetime,
            ]
        ],
    ) -> str:
        formattedIntervals: list[
            str
        ] = []

        for interval in (
            missingIntervals
        ):
            start = interval[0]
            end = interval[1]

            startTime = (
                start.strftime(
                    "%H:%M:%S"
                )
            )

            endTime = (
                end.strftime(
                    "%H:%M:%S"
                )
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

        outLine = " ".join(
            formattedIntervals
        )

        return outLine

    def UpdateProgress(
        self,
        itemIndex: int,
        progress: int,
    ) -> None:
        item = self.file_table.item(
            itemIndex,
            4,
        )

        if item is None:
            item = QTableWidgetItem()

            self.file_table.setItem(
                itemIndex,
                4,
                item,
            )

        item.setText(
            f"{progress}%"
        )

        self.file_table.viewport().update()

    def UpdateStatus(
        self,
        itemIndex: int,
        status: str,
        availability: str,
        duration: str,
    ) -> None:
        values = (
            (
                5,
                status,
            ),
            (
                2,
                availability,
            ),
            (
                3,
                duration,
            ),
        )

        for column, value in values:
            item = self.file_table.item(
                itemIndex,
                column,
            )

            if item is None:
                item = (
                    QTableWidgetItem()
                )

                self.file_table.setItem(
                    itemIndex,
                    column,
                    item,
                )

            item.setText(
                value
            )

        statusItem = (
            self.file_table.item(
                itemIndex,
                5,
            )
        )

        if status == "Waiting...":
            color = QColor(
                "tomato"
            )

        elif status == "Working...":
            color = QColor(
                "green"
            )

        elif status == "Finished":
            color = QColor(
                "wheat"
            )

        elif status == "File Error":
            color = QColor(
                "red"
            )

        else:
            color = QColor(
                "white"
            )

        statusItem.setBackground(
            color
        )
