from datetime import datetime, timedelta


class zUtil:
    @staticmethod
    def GetRinexVersion(
        filename: str,
    ) -> float:
        try:
            with open(
                filename,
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

    @staticmethod
    def ParseEpochDateTime(
        line: str,
    ) -> datetime | None:
        if not line.startswith(">"):
            return None

        try:
            parts = line.split()

            if len(parts) < 7:
                return None

            year = int(parts[1])
            month = int(parts[2])
            day = int(parts[3])
            hour = int(parts[4])
            minute = int(parts[5])
            second = float(parts[6])

            return datetime(
                year,
                month,
                day,
                hour,
                minute,
                0,
            ) + timedelta(
                seconds=second
            )

        except Exception as ex:
            print(
                "Failed to parse epoch line '"
                + line
                + "': "
                + str(ex)
            )
            return None

    @staticmethod
    def GetFirstEpochFromFile(
        filePath: str,
    ) -> datetime | None:
        try:
            headerEnded = False

            with open(
                filePath,
                "r",
                encoding="utf-8-sig",
            ) as file:
                for line in file:
                    line = line.rstrip(
                        "\r\n"
                    )

                    if not headerEnded:
                        if "END OF HEADER" in line:
                            headerEnded = True
                        continue

                    if line.startswith(">"):
                        return zUtil.ParseEpochDateTime(
                            line
                        )

        except OSError as ex:
            print(
                "Error reading file "
                + filePath
                + ": "
                + str(ex)
            )

        except Exception as ex:
            print(
                "An unexpected error occurred while "
                "processing "
                + filePath
                + ": "
                + str(ex)
            )

        return None
