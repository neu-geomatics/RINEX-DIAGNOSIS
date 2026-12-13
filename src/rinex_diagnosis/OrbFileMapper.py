import os
from datetime import datetime, timedelta


class OrbFileMapper:
    def __init__(
        self,
        folderPath: str,
    ) -> None:
        self.fileMap: dict[datetime, str] = {}

        if not os.path.isdir(folderPath):
            return

        for entry in os.scandir(folderPath):
            if not entry.is_file():
                continue

            # Original C#:
            # Directory.GetFiles(folderPath, "*.rnx")
            #
            # The original application runs on Windows, where
            # extension matching is effectively case-insensitive.
            if not entry.name.lower().endswith(".rnx"):
                continue

            filePath = entry.path
            fileName = entry.name

            # Example filename:
            # WUM0MGXRAP_20230070000_01D_05M_ORB.SP3
            parts = fileName.split("_")

            if len(parts) < 3:
                continue

            datePart = parts[2]

            if len(datePart) < 7:
                continue

            try:
                year = int(datePart[0:4])
                doy = int(datePart[4:7])
            except ValueError:
                continue

            try:
                date = datetime(
                    year,
                    1,
                    1,
                ) + timedelta(
                    days=doy - 1
                )

                if date not in self.fileMap:
                    self.fileMap[date] = filePath

            except Exception as ex:
                print(
                    "Error parsing date for file: "
                    + fileName
                    + " - "
                    + str(ex)
                )

    def GetFileForDate(
        self,
        date: datetime,
    ) -> str | None:
        date = datetime(
            date.year,
            date.month,
            date.day,
        )

        if date in self.fileMap:
            return self.fileMap[date]

        return None
