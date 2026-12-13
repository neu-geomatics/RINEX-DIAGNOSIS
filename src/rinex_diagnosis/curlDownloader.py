import asyncio
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from rinex_diagnosis.CddisCredentialManager import (
    CddisCredentialManager,
)
from rinex_diagnosis.gVar import gVar


@dataclass
class CurlDownloadResult:
    Succeeded: bool = False
    FileName: str = ""
    FileUrl: str = ""
    OutputFilePath: str = ""
    ErrorMessage: str = ""


class CurlDownloader:
    @staticmethod
    async def TryDownloadFileWithCurlAsync(
        fileUrl: str,
        outputDirectory: str,
        fileName: str,
        semaphore: asyncio.Semaphore,
        reportFileProgress: (
            Callable[[int], None] | None
        ) = None,
        cancel_event=None,
    ) -> bool:
        result = await (
            CurlDownloader
            .DownloadFileWithCurlAsync(
                fileUrl,
                outputDirectory,
                fileName,
                semaphore,
                reportFileProgress,
                cancel_event,
            )
        )

        return result.Succeeded

    @staticmethod
    async def DownloadFileWithCurlAsync(
        fileUrl: str,
        outputDirectory: str,
        fileName: str,
        semaphore: asyncio.Semaphore,
        reportFileProgress: (
            Callable[[int], None] | None
        ) = None,
        cancel_event=None,
    ) -> CurlDownloadResult:
        async with semaphore:
            return await asyncio.to_thread(
                CurlDownloader
                ._DownloadFileWithCurl,
                fileUrl,
                outputDirectory,
                fileName,
                reportFileProgress,
                cancel_event,
            )

    @staticmethod
    def _DownloadFileWithCurl(
        fileUrl: str,
        outputDirectory: str,
        fileName: str,
        reportFileProgress: (
            Callable[[int], None] | None
        ),
        cancel_event,
    ) -> CurlDownloadResult:
        outputFilePath = str(
            Path(outputDirectory)
            / fileName
        )

        try:
            cookieFile = str(
                Path(
                    tempfile.gettempdir()
                )
                / "cddis_cookies.txt"
            )

            (
                _,
                _,
            ) = (
                CddisCredentialManager
                .TryEnsureNetrc()
            )

            netrcPath = (
                CurlDownloader
                .FindNetrcPath()
            )

            if not netrcPath:
                return (
                    CurlDownloader
                    .CreateFailure(
                        fileName,
                        fileUrl,
                        outputFilePath,
                        (
                            "CDDIS credentials were not found. "
                            "Checked: "
                            + ", ".join(
                                CurlDownloader
                                .GetNetrcCandidatePaths()
                            )
                            + ". Create _netrc in "
                            + gVar.UserProgramFolder
                            + " or fill in "
                            + CddisCredentialManager
                            .PreferredCddisUserPath()
                            + " with username/password entries."
                        ),
                    )
                )

            Path(
                outputDirectory
            ).mkdir(
                parents=True,
                exist_ok=True,
            )

            arguments = [
                "curl",
                "--netrc-file",
                netrcPath,
                "-L",
                "-c",
                cookieFile,
                "-b",
                cookieFile,
                "-f",
                "-s",
                "-S",
                "-o",
                outputFilePath,
                fileUrl,
            ]

            if reportFileProgress is not None:
                reportFileProgress(1)

            creationflags = (
                subprocess.CREATE_NO_WINDOW
                if os.name == "nt"
                else 0
            )

            process = subprocess.Popen(
                arguments,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                creationflags=creationflags,
            )

            while True:
                if (
                    cancel_event is not None
                    and cancel_event.is_set()
                ):
                    process.terminate()

                    try:
                        process.communicate(
                            timeout=2.0
                        )
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.communicate()

                    return (
                        CurlDownloader
                        .CreateFailure(
                            fileName,
                            fileUrl,
                            outputFilePath,
                            "Canceled",
                        )
                    )

                try:
                    stdout, stderr = (
                        process.communicate(
                            timeout=0.1
                        )
                    )
                    break

                except subprocess.TimeoutExpired:
                    continue

            outputPath = Path(
                outputFilePath
            )

            if (
                process.returncode == 0
                and outputPath.is_file()
                and outputPath.stat().st_size > 0
            ):
                if reportFileProgress is not None:
                    reportFileProgress(100)

                return CurlDownloadResult(
                    Succeeded=True,
                    FileName=fileName,
                    FileUrl=fileUrl,
                    OutputFilePath=(
                        outputFilePath
                    ),
                )

            error = (
                stderr
                if stderr.strip()
                else stdout
            )

            if not error.strip():
                error = (
                    "curl exited with code "
                    + str(
                        process.returncode
                    )
                    + "."
                )
            else:
                error = (
                    "curl exited with code "
                    + str(
                        process.returncode
                    )
                    + ": "
                    + error.strip()
                )

            if (
                outputPath.is_file()
                and outputPath.stat().st_size == 0
            ):
                outputPath.unlink()

            return (
                CurlDownloader
                .CreateFailure(
                    fileName,
                    fileUrl,
                    outputFilePath,
                    error,
                )
            )

        except Exception as ex:
            return (
                CurlDownloader
                .CreateFailure(
                    fileName,
                    fileUrl,
                    outputFilePath,
                    str(ex),
                )
            )

    @staticmethod
    def CreateFailure(
        fileName: str,
        fileUrl: str,
        outputFilePath: str,
        errorMessage: str,
    ) -> CurlDownloadResult:
        return CurlDownloadResult(
            Succeeded=False,
            FileName=fileName,
            FileUrl=fileUrl,
            OutputFilePath=(
                outputFilePath
            ),
            ErrorMessage=errorMessage,
        )

    @staticmethod
    def FindNetrcPath() -> str | None:
        for path in (
            CurlDownloader
            .GetNetrcCandidatePaths()
        ):
            if Path(path).is_file():
                return path

        return None

    @staticmethod
    def GetNetrcCandidatePaths() -> list[str]:
        userFolder = Path.home()

        return [
            str(
                Path(
                    gVar.UserProgramFolder
                )
                / "_netrc"
            ),
            str(
                userFolder
                / "_netrc"
            ),
            str(
                userFolder
                / ".netrc"
            ),
            str(
                userFolder
                / ".RinexDiagnosis"
                / "_netrc"
            ),
            str(
                Path(
                    gVar.ProgramFolder
                )
                / "_netrc"
            ),
        ]
